#!/usr/bin/env bash
# Register gen5w-vm in Claude Code CLI (user scope)
claude mcp add --scope user \
  -e GEN5W_VM_HOST="vmuser@192.168.1.50" \
  -e GEN5W_VM_DIR="~/ioniq5-gen5w_l-vm" \
  -e GEN5W_VM_PORT="22" \
  gen5w-vm -- python3 /ABSOLUTE/PATH/TO/gen5w-vm-bench/mcp/gen5w_mcp_server.py
