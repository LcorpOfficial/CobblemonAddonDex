"""Render a single Caddy site fragment from a validated public hostname."""
import argparse
import re


def render(domain):
    domain = domain.lower()
    labels = domain.split(".")
    if (len(domain) > 253 or len(labels) < 2
            or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                       for label in labels)
            or not re.fullmatch(r"[a-z]{2,63}|xn--[a-z0-9-]+", labels[-1])):
        raise ValueError("Use a public DNS hostname such as dex.example.com (no URL or port).")
    return (f"{domain} {{\n"
            "    encode zstd gzip\n"
            "    reverse_proxy 127.0.0.1:5001\n"
            "}\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("domain")
    args = parser.parse_args()
    try:
        print(render(args.domain), end="")
    except ValueError as error:
        parser.error(str(error))
