"""Render a benchmark JSON record into a README section and SVG chart."""

import argparse
from html import escape
import json
import math
from pathlib import Path

from benchmark import CLIENTS, SIZE_BY_MODE


START = "<!-- benchmark:start -->"
END = "<!-- benchmark:end -->"
COLORS = ("#00695d", "#2374ab", "#92601a", "#8e4785", "#aa473d")
METRICS = (
    ("Throughput", "MiB/s", (("Upload", "upload", None), ("Download", "download", None)), "mib_s"),
    ("Mean CPU", "% of one core", (
        ("Idle before upload", "upload", "idle"), ("Uploading", "upload", "transfer"),
        ("Idle before download", "download", "idle"), ("Downloading", "download", "transfer"),
    ), "cpu_pct"),
    ("Sampled peak memory", "MiB RSS", (
        ("Idle before upload", "upload", "idle"), ("Uploading", "upload", "transfer"),
        ("Idle before download", "download", "idle"), ("Downloading", "download", "transfer"),
    ), "peak_rss_mib"),
)


def index_results(report):
    indexed = {}
    expected = {(mode, lib, direction) for mode in SIZE_BY_MODE for lib in CLIENTS
                for direction in ("upload", "download")}
    for row in report["results"]:
        key = (row["mode"], row["library"], row["direction"])
        if key not in expected or key in indexed:
            raise ValueError("unexpected or repeated benchmark result")
        if (row["status"] == "ok" and row["direction"] == "download"
                and row["sha256_verified"] is not True):
            raise ValueError("unverified download marked successful")
        indexed[key] = row
    if indexed.keys() != expected:
        raise ValueError("incomplete benchmark matrix")
    return indexed


def metric_value(row, phase, metric):
    if phase is None:
        return row[metric] if row["status"] == "ok" else None
    metrics = row.get(phase)
    return metrics[metric] if metrics is not None else None


def measured_extremes(names, numbers):
    observed = [(name, number) for name, number in zip(names, numbers) if number is not None]
    if not observed:
        return "n/a", "n/a"
    lowest = min(number for _, number in observed)
    highest = max(number for _, number in observed)
    return (
        ", ".join(name for name, number in observed if number == lowest),
        ", ".join(name for name, number in observed if number == highest),
    )


def chart(report, indexed):
    names = [name for name, _ in CLIENTS.values()]
    group_height = 132
    heading_height = 58
    panel_gap = 15
    header_height = 90
    width = 1120
    height = header_height + sum(heading_height + group_height * len(phases) + panel_gap
                                 for _, _, phases, _ in METRICS) + 24
    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-labelledby="title desc">',
        '<title id="title">Telegram transfer benchmark</title>',
        '<desc id="desc">Bot and Premium transfer throughput, plus mean CPU and '
        'sampled peak memory while idle and transferring. Bars are labeled by library, with '
        'the lowest and highest measured libraries listed for each phase.</desc>',
        '<rect width="100%" height="100%" fill="#f3f6f5"/>',
        '<g font-family="sans-serif" fill="#102b25">',
    ]

    def text(x, y, value, size=13, bold=False, anchor="start"):
        weight = ' font-weight="bold"' if bold else ""
        svg.append(f'<text x="{x}" y="{y}" font-size="{size}" text-anchor="{anchor}"'
                   f'{weight}>{escape(str(value))}</text>')

    text(28, 42, "Telegram transfer benchmark", 26, True)
    host = report.get("host") or {}
    runner = " ".join(filter(None, (host.get("os"), host.get("arch")))) or "single runner"
    text(28, 66, f"Five clients / {runner} / single pass per case", 14)
    y = header_height
    for title, unit, phases, metric in METRICS:
        panel_height = heading_height + len(phases) * group_height
        for col, (mode, size) in enumerate(SIZE_BY_MODE.items()):
            x = 24 + col * 548
            svg.append(f'<rect x="{x}" y="{y}" width="524" height="{panel_height}" rx="10" fill="#fff" '
                       'stroke="#d7e2df"/>')
            text(x + 16, y + 27, f"{mode.title()} ({size / 1e9:g} GB) / {title} [{unit}]", 16, True)
            text(x + 16, y + 44, "Higher is better" if metric == "mib_s" else "Lower is better", 12)
            values = [
                [metric_value(indexed[mode, lib, direction], phase, metric) for lib in CLIENTS]
                for _, direction, phase in phases
            ]
            valid = [number for group in values for number in group if number is not None]
            if any(not math.isfinite(value) or value < 0 for value in valid):
                raise ValueError("invalid chart value")
            scale = max(valid, default=1) or 1
            for offset, ((label, _, _), numbers) in enumerate(zip(phases, values)):
                top = y + heading_height + offset * group_height
                text(x + 16, top + 9, label, 13, True)
                for j, (name, number) in enumerate(zip(names, numbers)):
                    yy = top + 16 + j * 15
                    text(x + 16, yy + 10, name, 12, True)
                    if number is None:
                        text(x + 506, yy + 10, "n/a", 11, anchor="end")
                    else:
                        bar = 352 * (number / scale)
                        svg.append(f'<rect x="{x + 99}" y="{yy}" width="352" height="10" rx="3" fill="#edf2f0"/>')
                        svg.append(f'<rect x="{x + 99}" y="{yy}" width="{bar:.2f}" height="10" '
                                   f'rx="3" fill="{COLORS[j]}"/>')
                        text(x + 506, yy + 10, f"{number:.1f}", 11, anchor="end")
                lowest, highest = measured_extremes(names, numbers)
                svg.append(f'<path d="M{x + 16} {top + 94}h492" stroke="#d7e2df"/>')
                text(x + 16, top + 108, f"Lowest: {lowest}", 11, True)
                text(x + 16, top + 122, f"Highest: {highest}", 11, True)
        y += panel_height + panel_gap
    text(28, height - 12, f"UTC {report['finished_at_utc']}  |  Missing measurements are not plotted.", 12)
    svg.extend(("</g>", "</svg>"))
    return "\n".join(svg) + "\n"


def format_cell(row):
    if row["status"] != "ok":
        return row["status"].replace("_", " ")
    waits = row["flood_waits"]
    return f"{row['mib_s']:.2f} / {waits if waits is not None else 'n/a'}"


def resource_cell(metrics):
    if metrics is None:
        return "n/a"
    return f"{metrics['cpu_pct']:.1f}% / {metrics['peak_rss_mib']:.1f} MiB"


def section(report, indexed):
    link = f" ([workflow run]({report['run_url']}))" if report.get("run_url") else ""
    lines = [
        "## Latest Benchmark", "",
        f"Finished `{report['finished_at_utc']}`{link}. [Raw results](results/latest.json).", "",
        "![Throughput, mean CPU, and peak RSS by library and phase](results/benchmark.svg)",
        "",
        "Successful cells show **MiB/s / observed flood waits**. "
        "`n/a` means not measured, not zero.", "",
        "| Client | Version | Bot upload | Bot download | Premium upload | Premium download |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for lib, (name, version) in report["clients"].items():
        cells = [format_cell(indexed[mode, lib, direction])
                 for mode in SIZE_BY_MODE for direction in ("upload", "download")]
        lines.append(f"| {name} | `{version}` | " + " | ".join(cells) + " |")
    lines.extend((
        "", "### CPU and Memory", "",
        "Cells show **mean CPU (% of one logical core) / sampled peak RSS**, measured "
        "separately during connected idle and transfer. CPU can exceed 100% with parallel work.",
    ))
    for mode in SIZE_BY_MODE:
        lines.extend((
            "", f"**{mode.title()}**", "",
            "| Client | Idle before upload | Uploading | Idle before download | Downloading |",
            "|---|---:|---:|---:|---:|",
        ))
        for lib, (name, _) in report["clients"].items():
            cells = [resource_cell(indexed[mode, lib, direction].get(phase))
                     for direction in ("upload", "download") for phase in ("idle", "transfer")]
            lines.append(f"| {name} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--readme", type=Path, required=True)
    parser.add_argument("--svg", type=Path, required=True)
    args = parser.parse_args()
    report = json.loads(args.results.read_text(encoding="utf-8"))
    indexed = index_results(report)
    readme = args.readme.read_text(encoding="utf-8")
    if readme.count(START) != 1 or readme.count(END) != 1 or readme.index(START) > readme.index(END):
        raise ValueError("README needs one ordered pair of benchmark markers")
    before, remainder = readme.split(START, 1)
    _, after = remainder.split(END, 1)
    args.svg.parent.mkdir(parents=True, exist_ok=True)
    args.svg.write_text(chart(report, indexed), encoding="utf-8")
    args.readme.write_text(before + START + "\n" + section(report, indexed) + "\n" + END + after,
                           encoding="utf-8")


if __name__ == "__main__":
    main()
