"""Render a Caddy site for HTTPS on a hostname or HTTP on an IPv4 address."""
import argparse
from ipaddress import IPv4Address
import re


def render(domain=None, *, ip=None):
    if (domain is None) == (ip is None):
        raise ValueError("Choose a domain for HTTPS or --ip IPV4_ADDRESS for HTTP.")
    if ip is not None:
        address = f"http://{IPv4Address(ip)}"
    else:
        domain = domain.lower()
        labels = domain.split(".")
        if (len(domain) > 253 or len(labels) < 2
                or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                           for label in labels)
                or not re.fullmatch(r"[a-z]{2,63}|xn--[a-z0-9-]+", labels[-1])):
            raise ValueError("Use a public DNS hostname such as dex.example.com (no URL or port).")
        address = domain
    return (f"{address} {{\n"
            "    encode zstd gzip\n"
            "    reverse_proxy 127.0.0.1:5001\n"
            "}\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("domain", nargs="?")
    parser.add_argument("--ip", metavar="IPV4_ADDRESS", help="Serve HTTP on this IPv4 address without a domain.")
    args = parser.parse_args()
    try:
        print(render(args.domain, ip=args.ip), end="")
    except ValueError as error:
        parser.error(str(error))
