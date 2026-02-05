# File Stats CLI

> A small Python CLI that scans a directory and reports file statistics.

## What We're Building

A command-line tool called `filestats` that takes a directory path, counts files grouped by extension, and outputs a summary. It should also write the raw data to a JSON file and post a summary to a webhook.

## Requirements

- Accept a directory path as a CLI argument (default: current directory)
- Recursively count files, grouped by extension (e.g., `.py: 12, .md: 3`)
- Print a formatted table to stdout showing: extension, count, total bytes
- Write the same data to `filestats-output.json` in the current directory
- Post a one-line summary (total files, total bytes) to the webhook URL in `WEBHOOK_URL` environment variable

## Context

- Python 3.11+, stdlib only (no third-party packages)
- Use `uv init` to set up the project
- Single module is fine — this is a small tool

## Out of Scope

- Following symlinks
- Watching for changes
- GUI
