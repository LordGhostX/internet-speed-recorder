#!/usr/bin/python3
"""Record an on-demand snapshot of this Mac's internet connection."""

import argparse
import fcntl
import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from statistics import mean, median
from uuid import uuid4
from zoneinfo import ZoneInfo

HISTORY_PATH = Path(__file__).resolve().with_name("measurements.jsonl")
UTC = ZoneInfo("UTC")
PING_TARGET = "1.1.1.1"
WAIT_BETWEEN_ATTEMPTS = 60

WIFI_QUERY = """
ObjC.import("CoreWLAN");
const wifi = $.CWWiFiClient.sharedWiFiClient.interface;
if (wifi.isNil()) {
    JSON.stringify({});
} else {
    const ssid = ObjC.unwrap(wifi.ssid);
    const channel = wifi.wlanChannel;
    const signal = Number(wifi.rssiValue);
    const channelNumber = channel.isNil() ? 0 : Number(channel.channelNumber);
    JSON.stringify({
        interface: ObjC.unwrap(wifi.interfaceName),
        ssid: typeof ssid === "string" && ssid.length > 0 ? ssid : null,
        rssi_dbm: signal < 0 ? signal : null,
        channel: channelNumber > 0 ? channelNumber : null
    });
}
"""


def run_command(command, timeout):
    return subprocess.run(
        command,
        capture_output=True,
        check=False,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env={**os.environ, "LC_ALL": "C"},
    )


def timestamp():
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def json_object(output):
    try:
        value = json.loads(output)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def route_interface(destination, family="-inet"):
    try:
        result = run_command(
            ["/sbin/route", "-n", "get", family, destination], timeout=3
        )
    except (OSError, subprocess.TimeoutExpired):
        return None

    if result.returncode != 0:
        return None

    match = re.search(r"^\s*interface:\s*(\S+)", result.stdout, re.MULTILINE)
    return match[1] if match else None


def default_interface():
    return route_interface("default") or route_interface("default", "-inet6")


def current_wifi():
    try:
        result = run_command(
            ["/usr/bin/osascript", "-l", "JavaScript", "-e", WIFI_QUERY],
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}

    if result.returncode != 0:
        return {}
    return json_object(result.stdout) or {}


def measure_ping():
    reading = {"target": PING_TARGET, "status": "error"}
    try:
        result = run_command(
            ["/sbin/ping", "-n", "-c", "20", "-i", "0.5", "-t", "15", PING_TARGET],
            timeout=20,
        )
    except subprocess.TimeoutExpired:
        return {**reading, "status": "timeout", "error": "Ping timed out"}
    except OSError as error:
        return {**reading, "error": str(error)}

    stderr = result.stderr.strip()
    send_error = re.search(
        r"^ping: (?:sendto:|.*: partial write:)", stderr, re.MULTILINE
    )
    counts = re.search(
        r"(\d+) packets transmitted, (\d+) packets received", result.stdout
    )
    if (
        result.returncode not in (0, 2)
        or not counts
        or send_error
        or (result.returncode == 2 and stderr)
    ):
        message = stderr or f"Could not read ping results (exit {result.returncode})"
        return {**reading, "error": message, "raw": result.stdout}

    sent, received = map(int, counts.groups())
    if sent == 0 or received > sent:
        return {**reading, "error": "Invalid ping packet counts", "raw": result.stdout}

    replies = {}
    for sequence, rtt in re.findall(
        r"\bicmp_seq=(\d+)\b.*?\btime=(\d+(?:\.\d+)?) ms", result.stdout
    ):
        replies.setdefault(int(sequence), float(rtt))

    samples = [
        {"sequence": sequence, "rtt_ms": rtt}
        for sequence, rtt in sorted(replies.items())
    ]
    times = [sample["rtt_ms"] for sample in samples]
    differences = [
        abs(times[index] - times[index - 1]) for index in range(1, len(times))
    ]

    return {
        **reading,
        "status": "ok",
        "sent": sent,
        "received": received,
        "loss_pct": 100 * (sent - received) / sent,
        "median_ms": median(times) if times else None,
        "jitter_ms": mean(differences) if differences else None,
        "samples": samples,
    }


def apple_metric(output, key):
    value = output.get(key)
    if type(value) in (int, float) and math.isfinite(value) and value >= 0:
        return value
    return None


def measure_speed():
    try:
        result = run_command(["/usr/bin/networkQuality", "-c", "-s"], timeout=120)
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "error": "Apple speed test timed out"}
    except OSError as error:
        return {"status": "error", "error": str(error)}

    output = json_object(result.stdout)
    if output is None:
        message = (
            result.stderr.strip() or "Apple speed test did not return a JSON object"
        )
        return {"status": "error", "error": message, "raw": result.stdout}

    down = apple_metric(output, "dl_throughput")
    up = apple_metric(output, "ul_throughput")
    reading = {
        "status": "ok",
        "download_mbps": down / 1_000_000 if down is not None else None,
        "upload_mbps": up / 1_000_000 if up is not None else None,
        "idle_latency_ms": apple_metric(output, "base_rtt"),
        "download_responsiveness_rpm": apple_metric(output, "dl_responsiveness"),
        "upload_responsiveness_rpm": apple_metric(output, "ul_responsiveness"),
        "raw": output,
    }

    if output.get("error_domain") is not None or output.get("error_code") is not None:
        domain = output.get("error_domain")
        code = output.get("error_code")
        reading.update(
            status="error", error=f"Apple speed test failed ({domain}, {code})"
        )
    elif result.returncode != 0:
        message = (
            result.stderr.strip()
            or f"Apple speed test exited with code {result.returncode}"
        )
        reading.update(status="error", error=message)
    elif down is None or up is None:
        reading.update(
            status="error", error="Apple speed test did not report both speeds"
        )

    return reading


def metric_text(value, unit):
    return "n/a" if value is None else f"{value:.2f} {unit}"


def print_readings(record):
    ping = record["ping"]
    if ping["status"] == "ok":
        print(
            f"Ping {metric_text(ping['median_ms'], 'ms')} (median), "
            f"jitter {metric_text(ping['jitter_ms'], 'ms')}, "
            f"packet loss {ping['loss_pct']:.1f}%"
        )
    elif "error" in ping:
        print(f"Ping: {ping['error']}")

    speed = record["speed"]
    if speed["status"] == "ok":
        print(
            f"Download {metric_text(speed['download_mbps'], 'Mbps')}, "
            f"upload {metric_text(speed['upload_mbps'], 'Mbps')}, "
            f"idle latency {metric_text(speed['idle_latency_ms'], 'ms')}"
        )
        print(
            "Responsiveness under load: "
            f"{metric_text(speed['download_responsiveness_rpm'], 'RPM')} download, "
            f"{metric_text(speed['upload_responsiveness_rpm'], 'RPM')} upload"
        )
    elif "error" in speed:
        print(f"Speed: {speed['error']}")


def save_record(history, record):
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    previous_end = history.tell()
    try:
        if history.write(line) != len(line):
            raise OSError("Only part of the measurement could be written")
    except (OSError, KeyboardInterrupt):
        history.truncate(previous_end)
        raise


def record_batch(args, history):
    batch_id = str(uuid4())
    entered_ssid = args.ssid
    prompted = False
    had_error = False

    for attempt in range(1, args.count + 1):
        if attempt > 1:
            print(
                f"Waiting {WAIT_BETWEEN_ATTEMPTS} seconds before the next set…",
                flush=True,
            )
            time.sleep(WAIT_BETWEEN_ATTEMPTS)

        record = {
            "batch_id": batch_id,
            "attempt": attempt,
            "started_at": timestamp(),
            "wifi_interface": None,
            "ssid": None,
            "ssid_source": None,
            "rssi_dbm": None,
            "channel": None,
            "note": args.note,
            "ping": {"status": "not_run"},
            "speed": {"status": "not_run"},
        }
        active_test = None
        interrupted = False
        wifi = {}
        ping_interface = None
        speed_interface = None
        print(f"Set {attempt} of {args.count}", flush=True)

        try:
            wifi = current_wifi()
            ping_interface = route_interface(PING_TARGET)
            active_test = "ping"
            print(f"Pinging {PING_TARGET}…", flush=True)
            record["started_at"] = timestamp()
            record["ping"] = measure_ping()

            speed_interface = default_interface()
            active_test = "speed"
            print("Measuring download and upload speed…", flush=True)
            record["speed"] = measure_speed()
        except KeyboardInterrupt:
            interrupted = True
            if active_test and record[active_test]["status"] == "not_run":
                record[active_test]["status"] = "interrupted"
        record["finished_at"] = timestamp()

        speed_output = record["speed"].get("raw")
        if isinstance(speed_output, dict):
            tested_interface = speed_output.get("interface_name")
            if isinstance(tested_interface, str) and tested_interface:
                speed_interface = tested_interface

        record["ping"] = {**record["ping"], "interface": ping_interface}
        record["speed"] = {**record["speed"], "interface": speed_interface}
        record["interface"] = speed_interface or ping_interface

        wifi_interface = wifi.get("interface")
        if wifi_interface and wifi_interface in (ping_interface, speed_interface):
            record["wifi_interface"] = wifi_interface
            record["rssi_dbm"] = wifi.get("rssi_dbm")
            record["channel"] = wifi.get("channel")
            detected_ssid = wifi.get("ssid")
            if (
                not detected_ssid
                and not entered_ssid
                and not prompted
                and not interrupted
                and sys.stdin.isatty()
            ):
                prompted = True
                try:
                    response = input(
                        "Wi-Fi name for this batch (Enter to leave blank): "
                    )
                    entered_ssid = response if response.strip() else None
                except EOFError:
                    pass
                except KeyboardInterrupt:
                    interrupted = True

            if args.ssid or (entered_ssid and not detected_ssid):
                record.update(ssid=entered_ssid, ssid_source="entered")
            elif detected_ssid:
                record.update(ssid=detected_ssid, ssid_source="detected")
            else:
                record["ssid_source"] = "unavailable"
        elif args.ssid and (not wifi_interface or not record["interface"]):
            record.update(ssid=args.ssid, ssid_source="entered")

        successes = sum(record[name]["status"] == "ok" for name in ("ping", "speed"))
        if interrupted:
            record["status"] = "interrupted"
        else:
            record["status"] = ("error", "partial", "ok")[successes]

        save_record(history, record)
        print_readings(record)
        print(f"Saved set {attempt} to {history.name}", flush=True)

        if interrupted:
            print("Stopped.", file=sys.stderr)
            return 130
        had_error = had_error or successes != 2

    return int(had_error)


def main(argv=None, history_path=HISTORY_PATH):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--count",
        type=int,
        default=3,
        help="number of sets to record (default: %(default)s)",
    )
    parser.add_argument("--ssid", help="Wi-Fi name to record for this batch")
    parser.add_argument("--note", help="optional note to save with each set")
    args = parser.parse_args(argv)
    if args.count < 1:
        parser.error("--count must be at least 1")
    if args.ssid is not None and not args.ssid.strip():
        parser.error("--ssid must contain a Wi-Fi name")

    try:
        with open(history_path, "a+b", buffering=0) as history:
            try:
                fcntl.flock(history, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("Another measurement batch is already running.", file=sys.stderr)
                return 1

            if history.seek(0, os.SEEK_END):
                history.seek(-1, os.SEEK_END)
                if history.read(1) != b"\n":
                    print(
                        f"Could not append to {history.name}. "
                        "The history ends with an incomplete line.",
                        file=sys.stderr,
                    )
                    return 1

            return record_batch(args, history)
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        return 130
    except OSError as error:
        print(f"Could not save measurements: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
