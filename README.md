# IRR Config Generation

Generates customer ASNs and BIRD prefix configuration from `AS-CATHRIX-CUST`, and synchronizes the result to ARIN.

## Algorithm

1. Read `AS-CATHRIX-CUST` recursively. Follow nested AS-SETs, resolving each AS-SET at most once, and collect every ASN reached.
2. Read the own members of `AS-CATHRIX-SELF`, skip `AS-CR`, and merge them with the customer ASNs.
3. Look up exact prefixes for the merged ASNs.
4. Write `irr.conf` and `result.txt`.
5. Publish the merged ASNs to `AS-CATHRIX`, and the flattened customer ASNs to `AS-CR`.

## Parameters

`config/irr.json`:

| Parameter          | Description                                             |
|--------------------|---------------------------------------------------------|
| `full_set`         | Generated full AS-SET, default `AS-CATHRIX`             |
| `self_set`         | Own ASNs AS-SET, default `AS-CATHRIX-SELF`              |
| `customer_set`     | Customer AS-SET, default `AS-CATHRIX-CUST`              |
| `target_set`       | Flattened customer AS-SET, default `AS-CR`              |
| `irr_host`         | IRRd server, default `rr.ntt.net`                       |
| `irr_port`         | IRRd port, default `43`                                 |

Environment variables:

| Variable       | Description                           |
|----------------|---------------------------------------|
| `ARIN_API_KEY` | ARIN API key, required for publishing |

## Commands

```sh
python3 scripts/irr.py sync                  # generate only
python3 scripts/irr.py sync --publish        # generate and publish to ARIN
python3 -m unittest discover -s tests        # run tests
```

## Output

- `irr.conf`: `ALL_ASNS`, `ALL_PREFIXES_V4`, `ALL_PREFIXES_V6`
- `result.txt`: counts and deltas from the previous run
