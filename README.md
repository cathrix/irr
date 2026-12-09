# IRR Config Generation

Reads direct ASN members of `AS-CATHRIX-SELF`, `AS-CATHRIX-CUST`, and `AS-CATHRIX-INDIRECT`. It skips nested AS-SETs, deduplicates ASNs, and looks up their exact IPv4 and IPv6 prefixes. Configure the input sets and IRRd server in [config/irr.json](config/irr.json).

```sh
python3 scripts/irr.py generate               # Generate local files
python3 scripts/irr.py sync --publish         # Generate and replace AS-CATHRIX members in ARIN
python3 -m unittest discover -s tests        # Run tests
```

Set `ARIN_API_KEY` before publishing. Output goes to `generated/` by default:

- `irr.conf` contains the BIRD ASN and prefix sets.
- `result.txt` and `result.json` contain counts and changes since the previous run.
