#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Entry shim; the implementation lives in `agent_gateway.cli.minod`."""

import sys

from agent_gateway.cli.minod import main

if __name__ == "__main__":
    sys.exit(main())
