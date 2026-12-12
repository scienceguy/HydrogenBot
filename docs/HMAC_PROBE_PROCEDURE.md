# HMAC Probe Procedure

**Purpose:** Verify that the n8n API key secret resolves to a MATCH with the workflow's signing path.
**Scope:** Credential MATCH legs only - resolution legs are already recorded.
**Output:** "PASS <timestamp>" or "FAIL <timestamp>" ONLY - no secrets, no process names.

## Operator Invocation

The script is designed as an operator-run probe. It must never be run without explicit operator
acknowledgment, and the n8n-side secret must never be printed, stored, or exposed in any output.

### Command

```bash
python3 scripts/hmac_match_probe.py --operator-ack
```

### Required Flag

`--operator-ack` - This flag is **mandatory**. The script will refuse to run (exit with error)
if the flag is not provided. By passing this flag, the operator confirms:

1. They accept that the n8n API key secret will be read BY REFERENCE from `~/.secrets/bw/n8n_api_key`
2. The secret will never be printed, stored in a persistent variable, or exposed in any output
3. The only output from this script will be "PASS <timestamp>" or "FAIL <timestamp>"
4. The secret will be zeroed from memory immediately after HMAC computation

### Output Format

The script prints exactly one line to stdout:

- `PASS <timestamp>` - if the HMAC verification succeeds
- `FAIL <timestamp>` - if the HMAC verification fails

Where `<timestamp>` is the current UTC epoch seconds as a string.

**Absolute prohibition on any other output:**
- No secret values, ever
- No process names or PIDs
- No file paths
- No error details that reveal the secret
- No verbose or debugging information
- If the script encounters an error that would reveal the secret, it must exit silently
  with a non-zero exit code and produce NO stdout output

## Probe Logic

1. **Read secret BY REFERENCE** - The script opens `~/.secrets/bw/n8n_api_key` and reads the
   bytes, but the secret is never stored in a variable that persists beyond the immediate HMAC
   computation. The file path is constructed mechanically; the secret is read and immediately
   used.

2. **Compute HMAC-SHA256** - Sign the message `"{nonce}:{timestamp}"` using HMAC-SHA256 with
   the retrieved secret. The nonce is auto-generated (timestamp-based), and the timestamp is
   the current UTC epoch seconds.

3. **Verify with `hmac.compare_digest`** - Perform a timing-safe comparison of the computed
   HMAC against the expected signature. The comparison uses `hmac.compare_digest` to prevent
   timing attacks.

4. **Output result** - Print exactly `PASS <timestamp>` or `FAIL <timestamp>` to stdout.
   Then exit. The secret is zeroed from memory before exit.

## Secret Handling Policy

- **Never printed:** The secret value is never passed to print(), logging, or any output function.
- **Never stored:** The secret is not saved in a variable that persists beyond the function scope.
- **BY REFERENCE only:** The script resolves the path `~/.secrets/bw/n8n_api_key` and reads the
  file at that path. The operator confirms this is the correct resolution method.
- **Immediate zeroing:** After HMAC computation, the secret bytes are zeroed from memory using
  `ctypes.memset` before the script exits.
- **File path only:** The only persistent artifact is the script itself and the secret file at
  `~/.secrets/bw/n8n_api_key`. The script name, docs, and this procedure do not contain the secret.

## Troubleshooting

### If the secret file does not exist

The script will exit with an error to stderr. The operator must create the file at:
`~/.secrets/bw/n8n_api_key`

containing the n8n API key secret (single line, no trailing newline necessary).

### If the script produces no stdout output

This means an error occurred before the HMAC could be computed. Check that the secret file
exists and is readable. The script exits with non-zero exit code in this case.

### If the output is neither PASS nor FAIL

Something unexpected happened. The script should only output one of these two formats.
Any other output indicates a bug in the script - report to the operator.

## Audit Recording

Each probe run should be recorded in the task ledger with:

- Date/timestamp of the run
- The `--operator-ack` flag confirmation
- The output line exactly as printed (PASS or FAIL, with timestamp)
- A note that the secret was read by reference and not stored

Example ledger entry:
```
## HMAC Probe 2026-12-12
Command: python3 scripts/hmac_match_probe.py --operator-ack
Output: PASS 1797145200
Note: Secret read by reference from ~/.secrets/bw/n8n_api_key; never printed or stored.
```

## Pass/Fail Criteria

| Outcome | Criteria |
|---|---|
| **PASS** | HMAC-SHA256 of nonce+timestamp with the n8n-side secret matches the expected signature, verified via `hmac.compare_digest` |
| **FAIL** | The computed HMAC does not match the expected signature (should not occur with correct secret and verification path) |
| **ERROR (silent)** | Secret file missing or unreadable - script exits with non-zero code, no stdout output |