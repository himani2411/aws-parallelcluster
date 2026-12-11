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
"""Helpers for user-created Slurm reservations and the clustermgtd behavior around reserved nodes."""
import logging
import re
import time

from assertpy import assert_that
from retrying import retry
from time_utils import minutes, seconds
from utils import retrieve_clustermgtd_conf_path, retrieve_supervisorctl_path

from tests.common.assertions import assert_lines_in_logs

CLUSTERMGTD_LOG = "/var/log/parallelcluster/clustermgtd"


def shorten_clustermgtd_loop(remote_command_executor, loop_time=30):
    """Reduce the clustermgtd loop interval and restart the daemon so node maintenance actions surface quickly."""
    clustermgtd_conf_path = retrieve_clustermgtd_conf_path(remote_command_executor)
    remote_command_executor.run_remote_command(
        f"sudo sed -i '/^loop_time /d' {clustermgtd_conf_path}; "
        f"echo 'loop_time = {loop_time}' | sudo tee -a {clustermgtd_conf_path}"
    )
    remote_command_executor.clear_clustermgtd_log()
    supervisorctl_path = retrieve_supervisorctl_path(remote_command_executor)
    remote_command_executor.run_remote_command(f"sudo {supervisorctl_path} restart clustermgtd")
    retry(wait_fixed=seconds(20), stop_max_delay=minutes(2))(assert_lines_in_logs)(
        remote_command_executor, [CLUSTERMGTD_LOG], ["ClusterManager Startup"]
    )


def get_node_state_flags(scheduler_commands, node):
    """Return the set of scontrol State flags for a node, e.g. {'IDLE', 'CLOUD', 'MAINTENANCE', 'RESERVED'}.

    Uses scontrol (not sinfo state codes) because reserved/maintenance nodes render with version-dependent
    suffix symbols in sinfo, whereas scontrol always reports the '+'-separated flag set.
    """
    node_info = scheduler_commands.get_node_info(node)
    # Negative lookbehind avoids matching the NextState= field that scontrol also prints.
    match = re.search(r"(?<!Next)State=(\S+)", node_info)
    assert_that(match, f"State not found for node {node}").is_not_none()
    return set(match.group(1).split("+"))


def create_maintenance_reservation(
    remote_command_executor, scheduler_commands, reservation_name, nodes, users, flags="maint"
):
    """Create a maintenance reservation on the given nodes and wait for them to enter MAINTENANCE+RESERVED.

    Use flags="maint,ignore_jobs" to reserve nodes that are running jobs (the jobs keep running).
    """
    nodelist = ",".join(nodes)
    logging.info(
        "Creating maintenance reservation %s (flags=%s) on nodes %s for users %s",
        reservation_name,
        flags,
        nodelist,
        users,
    )
    remote_command_executor.run_remote_command(
        "sudo -i scontrol create reservation "
        f"ReservationName={reservation_name} user={users} starttime=now duration=infinite "
        f"flags={flags} nodes={nodelist}"
    )
    result = remote_command_executor.run_remote_command(f"scontrol show ReservationName={reservation_name}")
    assert_that(result.stdout).contains("Flags=MAINT")

    # The MAINTENANCE+RESERVED flags do not propagate to the nodes instantly, so poll for them.
    @retry(wait_fixed=seconds(5), stop_max_delay=seconds(60))
    def _wait_reserved():
        for node in nodes:
            assert_that(get_node_state_flags(scheduler_commands, node)).contains("MAINTENANCE", "RESERVED")

    _wait_reserved()


def delete_slurm_reservation(remote_command_executor, reservation_name):
    logging.info("Deleting Slurm reservation %s", reservation_name)
    remote_command_executor.run_remote_command(f"sudo -i scontrol delete ReservationName={reservation_name}")


def submit_job_pinned_to_node(scheduler_commands, node, partition, command="hostname", other_options=None):
    """Submit an unreserved job pinned to a single node and return its job id."""
    result = scheduler_commands.submit_command(
        command, nodes=1, partition=partition, host=node, other_options=other_options
    )
    return scheduler_commands.assert_job_submitted(result.stdout)


def assert_job_stays_pending(scheduler_commands, job_id):
    """Confirm a job stays pending across a few polls, so a transient pending does not pass for a lasting block."""
    for _ in range(4):
        assert_that(scheduler_commands.get_job_info(job_id, field="JobState")).is_equal_to("PENDING")
        time.sleep(15)


def assert_reservation_cleared(scheduler_commands, node):
    """Wait for the MAINTENANCE+RESERVED flags to clear from a node after the reservation is deleted."""

    @retry(wait_fixed=seconds(10), stop_max_delay=minutes(1))
    def _check():
        assert_that(get_node_state_flags(scheduler_commands, node)).does_not_contain("MAINTENANCE", "RESERVED")

    _check()


def wait_node_settled_idle(scheduler_commands, node, attempts=30, interval_secs=30):
    """Wait for a node to bootstrap fully back to IDLE (not just appear) and return its final scontrol flags."""
    # "settled IDLE" excludes these transient/busy flags.
    unsettled_flags = {"DOWN", "POWERING_UP", "ALLOCATED", "MIXED", "COMPLETING", "DRAIN"}
    for _ in range(attempts):
        state_flags = get_node_state_flags(scheduler_commands, node)
        if "IDLE" in state_flags and not (state_flags & unsettled_flags):
            return state_flags
        time.sleep(interval_secs)
    return None
