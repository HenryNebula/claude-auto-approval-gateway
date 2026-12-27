"""Manage private review policies offline, without a client or provider connection."""

import argparse
import sqlite3
import sys

from claude_harness_gateway import config, review


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--prepare-policy",
        action="store_true",
        help="Pin the private review-policy.json with reviews disabled",
    )
    group.add_argument(
        "--disable", action="store_true", help="Disable gateway reviews on next start"
    )
    group.add_argument(
        "--enable", action="store_true", help="Validate and enable the prepared profile"
    )
    group.add_argument(
        "--check-prepared", action="store_true", help="Validate a saved profile offline"
    )
    args = parser.parse_args()
    path = config.config_dir() / "reviews.json"
    old = config.read_object(path) if path.exists() else None
    if args.disable:
        if old is not None:
            config.write_private(path, {**old, "enabled": False}, expected=old)
        print("Reviews disabled on next service start.")
        return
    provider = config.provider()
    if args.prepare_policy:
        if old is not None and old["enabled"] is not False:
            sys.exit("Disable reviews before replacing the prepared policy.")
        rules = review.policy_rules()
        review.Policy.from_rules(rules, provider)
        data = {"format": 2, "enabled": False, "sha256": review.policy_digest(rules)}
        config.write_private(path, data, expected=old)
        print("Review policy pinned. Gateway reviews are disabled.")
        return
    if old is None:
        sys.exit("Prepare a review policy first.")
    review.configured(provider, check_disabled=True)
    if args.enable:
        if old["enabled"] is False:
            config.write_private(path, {**old, "enabled": True}, expected=old)
        print("Reviews enabled for the next service start.")
    else:
        print("PASS private profile, policy checksum and model allowlist")


if __name__ == "__main__":
    try:
        main()
    except (
        KeyError,
        ValueError,
        OSError,
        TypeError,
        AttributeError,
        IndexError,
        sqlite3.Error,
        RecursionError,
    ):
        sys.exit(
            "FAIL check provider.json, private review policy and profile, or legacy capture"
        )
