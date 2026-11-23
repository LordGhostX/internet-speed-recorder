# Internet Speed Recorder

Run on-demand internet speed tests on your Mac and save the readings to a local file.

## Run it

Requires macOS with `networkQuality` and `/usr/bin/python3` (Python 3.9 or later). From this directory, run `./measure.py` to collect three sets of readings, with a 60-second pause between sets. Use `--count 1` for a single set.

If macOS hides the Wi-Fi name, the script asks for it once per run after the first set that uses Wi-Fi. Press Enter to leave it blank or pass `--ssid` to supply it up front. Use `--note` to label the readings from a run.

```sh
./measure.py --count 1 --ssid "My Wi-Fi" --note "Evening test"
```

## Read the results

Each set starts with 20 pings to `1.1.1.1` to measure median latency, jitter, and packet loss. Then Apple's `networkQuality` measures download and upload speeds, idle latency, and responsiveness during each transfer. Latency and jitter are in milliseconds, speeds are in Mbps, and responsiveness is in round trips per minute (RPM).

The script appends one JSON object per set to `measurements.jsonl` beside the script. Each record has UTC `started_at` and `finished_at` timestamps, the interfaces used by each test, Wi-Fi details when available, and any note you supplied. Failed tests are recorded alongside any readings that succeeded. Ctrl+C stops the batch and keeps the sets already saved.

The Apple result is the `raw` key inside the `speed` object, when Apple returns output. To view it for the latest set, run the following with `jq` installed.

```sh
tail -n 1 measurements.jsonl | jq '.speed.raw'
```
