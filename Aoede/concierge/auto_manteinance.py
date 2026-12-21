"""Compatibility entrypoint for installations with an existing maintenance cron."""

import logging

import reaper
import storage_maintenance


def purge_storage():
    logging.info("Storage maintenance: %s", storage_maintenance.maintain_storage())


if __name__ == "__main__":
    purge_storage()
    reaper.reap_idle_containers()
