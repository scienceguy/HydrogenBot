#!/usr/bin/env python3
"""Verify no duplicate top-level constant assignments in a config file.

Scans the given Python file via the AST for top-level `Assign` and `AnnAssign`
nodes that assign to the same name.  Prints one line per duplicate and exits
non-zero if any are found.

Usage: python3 scripts/verify_config_dupes.py /path/to/config.py
"""
import ast
import sys

if len(sys.argv) < 2:
    print("Usage: python3 scripts/verify_config_dupes.py /path/to/config.py", file=sys.stderr)
    sys.exit(2)

CONFIG_PATH = sys.argv[1]

with open(CONFIG_PATH) as f:
    tree = ast.parse(f.read())

# Collect top-level assignments: Assign (simple names) and AnnAssign (typed)
# that are at module level (not inside a function/class body).
# ast.iter_child_nodes(tree) gives direct children of the Module body.
constants = {}  # name -> first line number
dupes = []      # (name, first_line, second_line)

for node in ast.iter_child_nodes(tree):
    # Handle plain assignments: x = value
    if isinstance(node, ast.Assign):
        for target in node.targets:
            if isinstance(target, ast.Name):
                name = target.id
                if name in constants:
                    dupes.append((name, constants[name], node.lineno))
                else:
                    constants[name] = node.lineno
    # Handle annotated assignments: x: type = value  (or just x: type)
    elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        name = node.target.id
        # Only treat AnnAssign as a constant if there's a value (assignment part)
        if node.value is not None:
            if name in constants:
                dupes.append((name, constants[name], node.lineno))
            else:
                constants[name] = node.lineno

if dupes:
    print(f"[FAIL] Duplicate top-level constant assignments in {CONFIG_PATH}:")
    for name, first, second in dupes:
        print(f"  '{name}' assigned at line {first} and line {second}")
    print(f"Total top-level constants scanned: {len(constants)}")
    sys.exit(1)
else:
    print(f"[ok] No duplicate top-level constant assignments in {CONFIG_PATH}")
    print(f"Total top-level constants scanned: {len(constants)}")
    sys.exit(0)