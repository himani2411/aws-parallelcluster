# Copyright 2026 Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You may not use this file except in compliance
# with the License. A copy of the License is located at
#
# http://aws.amazon.com/apache2.0/
#
# or in the "LICENSE.txt" file accompanying this file. This file is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES
# OR CONDITIONS OF ANY KIND, express or implied. See the License for the specific language governing permissions and
# limitations under the License.
import logging

import boto3
import pytest
from assertpy import assert_that
from remote_command_executor import RemoteCommandExecutor
from retrying import retry
from time_utils import minutes, seconds
from utils import describe_cluster_instances, retrieve_resource_group_arn_from_resource

from tests.common.assertions import assert_no_errors_in_logs, wait_for_num_instances_in_cluster
from tests.common.hit_common import get_partition_nodes, wait_for_compute_nodes_states, wait_for_num_nodes_in_scheduler
from tests.common.slurm_reservation_utils import (
    assert_job_stays_pending,
    assert_reservation_cleared,
    create_maintenance_reservation,
    delete_slurm_reservation,
    get_node_state_flags,
    shorten_clustermgtd_loop,
    submit_job_pinned_to_node,
    wait_node_settled_idle,
)

QUEUE_NAME = "training"
COMPUTE_RESOURCE_NAME = "cr1"
COMPUTE_INSTANCE_TYPE = "t3.small"
# Split evenly by scaling_odcr_stack: ODCR A = 3, ODCR B = 3. Static count == total reserved capacity, so both ODCRs
# are fully used, as in the customer cluster.
NUM_STATIC_NODES = 6
RESERVATION_NAME = "maint_for_update"
RUNNING_JOB_SECONDS = 240


@pytest.mark.usefixtures("os", "instance", "scheduler")
def test_remove_odcr_from_live_cluster(
    region, pcluster_config_reader, clusters_factory, scaling_odcr_stack, scheduler_commands_factory
):
    """
    Remove one ODCR (and its nodes) from a live cluster whose static nodes target a Capacity Reservation group,
    without disrupting the nodes that stay.

    Procedure under test:
    1. Map the instances of the ODCR to remove to Slurm nodes (set A). Set B is the last N nodes the shrink removes.
    2. Create one maint,ignore_jobs Slurm reservation on A ∪ B: running jobs keep running, no new job lands there.
    3. Remove the ODCR from the resource group (outside the cluster config).
    4. When B is idle, update with only QueueUpdateStrategy: TERMINATE + reduced MinCount/MaxCount.
    5. Replace the nodes in A but not in B one at a time: they relaunch into the ODCR that stays.
    6. The removed ODCR has no cluster instances; delete the reservation; switch back to QueueUpdateStrategy: DRAIN.
    """
    odcr_stack = scaling_odcr_stack(NUM_STATIC_NODES, instance_type=COMPUTE_INSTANCE_TYPE)
    resource_group = odcr_stack.cfn_resources["integTestsScalingOdcrGroup"]
    odcr_to_remove = odcr_stack.cfn_resources["integTestsScalingOdcrA"]
    odcr_to_keep = odcr_stack.cfn_resources["integTestsScalingOdcrB"]
    resource_group_arn = retrieve_resource_group_arn_from_resource(resource_group)
    new_count = NUM_STATIC_NODES - _get_odcr(region, odcr_to_remove)["TotalInstanceCount"]

    config_params = dict(
        queue_name=QUEUE_NAME,
        compute_resource_name=COMPUTE_RESOURCE_NAME,
        compute_instance_type=COMPUTE_INSTANCE_TYPE,
        target_capacity_reservation_arn=resource_group_arn,
    )
    # The customer cluster runs with QueueUpdateStrategy: DRAIN.
    # Render to its own file: without output_file the template is overwritten and later renders would not change.
    cluster_config = pcluster_config_reader(
        output_file="pcluster.config.initial.yaml",
        queue_update_strategy="DRAIN",
        num_static_nodes=NUM_STATIC_NODES,
        **config_params,
    )
    cluster = clusters_factory(cluster_config)
    remote_command_executor = RemoteCommandExecutor(cluster)
    scheduler_commands = scheduler_commands_factory(remote_command_executor)

    wait_for_num_nodes_in_scheduler(scheduler_commands, NUM_STATIC_NODES, filter_by_partition=QUEUE_NAME)
    static_nodes, _ = get_partition_nodes(scheduler_commands.get_compute_nodes(QUEUE_NAME, all_nodes=True))
    wait_for_compute_nodes_states(scheduler_commands, static_nodes, expected_states=["idle"], stop_max_delay_secs=600)
    shorten_clustermgtd_loop(remote_command_executor)

    # Precondition: both ODCRs fully used, only by this cluster. Otherwise the swap in step 5 does not balance.
    node_to_instance = _map_nodes_to_instances(cluster, region, scheduler_commands, static_nodes)
    for odcr_id in (odcr_to_remove, odcr_to_keep):
        _assert_odcr_fully_used_by_cluster(region, odcr_id, node_to_instance)

    # Step 1: set A (nodes in the ODCR to remove) and set B (last N nodes, removed by the shrink).
    set_a = {node for node, instance in node_to_instance.items() if instance["CapacityReservationId"] == odcr_to_remove}
    set_b = {_static_node_name(index) for index in range(new_count + 1, NUM_STATIC_NODES + 1)}
    reserved_nodes = sorted(set_a | set_b)
    unreserved_nodes = sorted(set(static_nodes) - set_a - set_b)
    logging.info("Set A (in %s): %s; set B (removed by shrink): %s", odcr_to_remove, sorted(set_a), sorted(set_b))
    # Nodes outside A ∪ B must keep their instance for the whole procedure.
    untouched_instances = {node: node_to_instance[node]["InstanceId"] for node in unreserved_nodes}

    # Basic jobs are running on every node when the reservation is created.
    running_jobs = {
        node: submit_job_pinned_to_node(
            scheduler_commands,
            node,
            QUEUE_NAME,
            command=f"sleep {RUNNING_JOB_SECONDS}",
            other_options="--exclusive",
        )
        for node in static_nodes
    }
    for job_id in running_jobs.values():
        scheduler_commands.wait_job_running(job_id)

    # Step 2: one maint reservation on A ∪ B, created while jobs are running on those nodes.
    create_maintenance_reservation(
        remote_command_executor,
        scheduler_commands,
        RESERVATION_NAME,
        reserved_nodes,
        users="root",
        flags="maint,ignore_jobs",
    )
    _assert_no_new_jobs_on_reserved_nodes(scheduler_commands, running_jobs, reserved_nodes, unreserved_nodes)

    # Step 3: remove the ODCR from the group. New launches resolve the group at launch time, so no cluster update.
    logging.info("Removing %s from resource group %s", odcr_to_remove, resource_group)
    boto3.client("resource-groups", region_name=region).ungroup_resources(
        Group=resource_group, ResourceArns=[_get_odcr(region, odcr_to_remove)["CapacityReservationArn"]]
    )

    # Step 4: B must be idle with no jobs before the shrink. Shrink with only TERMINATE + counts.
    _assert_nodes_idle_without_jobs(remote_command_executor, scheduler_commands, sorted(set_b))
    update_config = pcluster_config_reader(
        output_file="pcluster.config.update.yaml",
        queue_update_strategy="TERMINATE",
        num_static_nodes=new_count,
        **config_params,
    )
    cluster.update(str(update_config))
    remaining_nodes = [_static_node_name(index) for index in range(1, new_count + 1)]
    _assert_static_nodes(scheduler_commands, remaining_nodes)
    wait_for_num_instances_in_cluster(cluster.cfn_name, region, new_count)
    _assert_instances_unchanged(cluster, region, scheduler_commands, untouched_instances)

    # Step 5: move the nodes in A but not in B out of the removed ODCR, one at a time.
    nodes_to_move = sorted(set_a - set_b)
    if not nodes_to_move:
        logging.warning("All nodes in %s were in the shrunk range, no replacement needed", odcr_to_remove)
    for node in nodes_to_move:
        _replace_reserved_node(
            cluster, region, remote_command_executor, scheduler_commands, node, node_to_instance[node], odcr_to_keep
        )

    # Step 6: the removed ODCR is empty, the kept one is still fully used by the remaining nodes.
    _wait_odcr_has_no_cluster_instances(cluster, region, odcr_to_remove)
    node_to_instance = _map_nodes_to_instances(cluster, region, scheduler_commands, remaining_nodes)
    _assert_odcr_fully_used_by_cluster(region, odcr_to_keep, node_to_instance)

    delete_slurm_reservation(remote_command_executor, RESERVATION_NAME)
    for node in set(remaining_nodes) & set(reserved_nodes):
        assert_reservation_cleared(scheduler_commands, node)
    job_id = scheduler_commands.assert_job_submitted(
        scheduler_commands.submit_command("hostname", nodes=new_count, partition=QUEUE_NAME).stdout
    )
    scheduler_commands.wait_job_completed(job_id)
    scheduler_commands.assert_job_succeeded(job_id)

    # Switching QueueUpdateStrategy back to DRAIN needs no fleet stop and does not replace any node.
    current_instances = {node: instance["InstanceId"] for node, instance in node_to_instance.items()}
    revert_config = pcluster_config_reader(
        output_file="pcluster.config.revert.yaml",
        queue_update_strategy="DRAIN",
        num_static_nodes=new_count,
        **config_params,
    )
    cluster.update(str(revert_config))
    _assert_instances_unchanged(cluster, region, scheduler_commands, current_instances)

    assert_no_errors_in_logs(remote_command_executor, "slurm", skip_ice=True)


def _static_node_name(index):
    return f"{QUEUE_NAME}-st-{COMPUTE_RESOURCE_NAME}-{index}"


def _get_odcr(region, odcr_id):
    return boto3.client("ec2", region_name=region).describe_capacity_reservations(CapacityReservationIds=[odcr_id])[
        "CapacityReservations"
    ][0]


def _map_nodes_to_instances(cluster, region, scheduler_commands, nodes):
    """Return {slurm node: EC2 instance}, matching each node's NodeAddr to the instance private IP."""
    ip_to_instance = {
        instance["PrivateIpAddress"]: instance
        for instance in describe_cluster_instances(cluster.cfn_name, region, filter_by_node_type="Compute")
    }
    node_to_instance = {}
    for node in nodes:
        node_addr = scheduler_commands.get_node_addr(node)
        assert_that(ip_to_instance).described_as(f"instance backing {node}").contains_key(node_addr)
        node_to_instance[node] = ip_to_instance[node_addr]
    return node_to_instance


def _assert_odcr_fully_used_by_cluster(region, odcr_id, node_to_instance):
    odcr = _get_odcr(region, odcr_id)
    cluster_instances_in_odcr = [i for i in node_to_instance.values() if i.get("CapacityReservationId") == odcr_id]
    assert_that(odcr["AvailableInstanceCount"]).described_as(f"{odcr_id} available").is_equal_to(0)
    assert_that(cluster_instances_in_odcr).described_as(f"cluster instances in {odcr_id}").is_length(
        odcr["TotalInstanceCount"]
    )


def _assert_no_new_jobs_on_reserved_nodes(scheduler_commands, running_jobs, reserved_nodes, unreserved_nodes):
    """Running jobs keep running on reserved nodes, new jobs never start there and only run on unreserved nodes."""
    for node in reserved_nodes:
        assert_that(scheduler_commands.get_job_info(running_jobs[node], field="JobState")).is_equal_to("RUNNING")

    pinned_job_id = submit_job_pinned_to_node(scheduler_commands, reserved_nodes[0], QUEUE_NAME)
    assert_job_stays_pending(scheduler_commands, pinned_job_id)

    # Unpinned jobs: they wait for the running jobs to finish, then must only start on unreserved nodes.
    unpinned_job_ids = [
        scheduler_commands.assert_job_submitted(
            scheduler_commands.submit_command(
                "hostname", nodes=1, partition=QUEUE_NAME, other_options="--exclusive"
            ).stdout
        )
        for _ in range(len(reserved_nodes) + len(unreserved_nodes))
    ]

    # The reservation does not affect jobs already running: they all complete.
    for job_id in running_jobs.values():
        scheduler_commands.wait_job_completed(job_id)
        scheduler_commands.assert_job_succeeded(job_id)
    for job_id in unpinned_job_ids:
        scheduler_commands.wait_job_completed(job_id)
        scheduler_commands.assert_job_succeeded(job_id)
        assert_that(unreserved_nodes).contains(scheduler_commands.get_job_info(job_id, field="NodeList"))

    assert_that(scheduler_commands.get_job_info(pinned_job_id, field="JobState")).is_equal_to("PENDING")
    scheduler_commands.cancel_job(pinned_job_id)


def _assert_static_nodes(scheduler_commands, expected_nodes):
    static_nodes, dynamic_nodes = get_partition_nodes(scheduler_commands.get_compute_nodes(QUEUE_NAME, all_nodes=True))
    assert_that(sorted(static_nodes)).is_equal_to(sorted(expected_nodes))
    assert_that(dynamic_nodes).is_empty()


def _assert_instances_unchanged(cluster, region, scheduler_commands, expected_node_to_instance_id):
    node_to_instance = _map_nodes_to_instances(cluster, region, scheduler_commands, expected_node_to_instance_id)
    actual = {node: instance["InstanceId"] for node, instance in node_to_instance.items()}
    assert_that(actual).is_equal_to(expected_node_to_instance_id)


def _assert_nodes_idle_without_jobs(remote_command_executor, scheduler_commands, nodes):
    """Assert the nodes are settled IDLE and no job (running or pending) is assigned to them."""
    for node in nodes:
        state_flags = wait_node_settled_idle(scheduler_commands, node, attempts=1)
        assert_that(state_flags).described_as(f"{node} is idle").is_not_none()
        jobs = remote_command_executor.run_remote_command(f"squeue -h -w {node} -o %i").stdout.strip()
        assert_that(jobs).described_as(f"jobs on {node}").is_empty()


def _replace_reserved_node(
    cluster, region, remote_command_executor, scheduler_commands, node, old_instance, expected_odcr_id
):
    """Force-replace a reserved idle node and check its new instance lands in the ODCR that stays in the group."""
    # Setting a node DOWN kills any job on it: only replace it once it is idle with no jobs.
    _assert_nodes_idle_without_jobs(remote_command_executor, scheduler_commands, [node])
    logging.info("Replacing %s (%s) out of %s", node, old_instance["InstanceId"], old_instance["CapacityReservationId"])
    scheduler_commands.set_nodes_state([node], state="down")
    recovered_flags = wait_node_settled_idle(scheduler_commands, node)
    assert_that(recovered_flags).described_as(f"{node} bootstrapped back to idle while reserved").is_not_none()
    assert_that(get_node_state_flags(scheduler_commands, node)).contains("MAINTENANCE", "RESERVED")

    new_instance = _map_nodes_to_instances(cluster, region, scheduler_commands, [node])[node]
    assert_that(new_instance["InstanceId"]).is_not_equal_to(old_instance["InstanceId"])
    # The freed slot in the kept ODCR is used, not On-Demand capacity outside the group.
    assert_that(new_instance.get("CapacityReservationId")).is_equal_to(expected_odcr_id)


@retry(wait_fixed=seconds(20), stop_max_delay=minutes(5))
def _wait_odcr_has_no_cluster_instances(cluster, region, odcr_id):
    in_odcr = [
        instance["InstanceId"]
        for instance in describe_cluster_instances(cluster.cfn_name, region, filter_by_node_type="Compute")
        if instance.get("CapacityReservationId") == odcr_id
    ]
    assert_that(in_odcr).described_as(f"cluster instances still in {odcr_id}").is_empty()
    odcr = _get_odcr(region, odcr_id)
    assert_that(odcr["AvailableInstanceCount"]).is_equal_to(odcr["TotalInstanceCount"])
