# IRR Config Generation

Merges direct ASNs from `AS-CATHRIX-SELF`, `AS-CATHRIX-CUST`, and `AS-CATHRIX-INDIRECT`. All member and prefix lookups use only ARIN, RIPE, APNIC, AFRINIC, and LACNIC.

Output: `generated/irr.conf`, `generated/result.txt`, and `generated/result.json`.

```sh
python3 scripts/irr.py generate           # Generate locally
python3 scripts/irr.py sync --publish     # Update AS-CATHRIX in ARIN (requires ARIN_API_KEY)
```
