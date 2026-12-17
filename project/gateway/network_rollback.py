#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立防火墙回滚入口：由 systemd-run 在确认超时后调用。"""
import sys

from webui import network_apply as NA


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    token = argv[0] if argv else None
    try:
        NA.rollback(token)
    except NA.NetworkError as exc:
        print("network rollback failed: %s" % exc.message, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
