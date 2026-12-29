"""Trusted local plugin developer CLI."""
import argparse
import json
import sys
from harness_sdk import describe, from_factory, load_plugin, read_json, scaffold, verify_fixture


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest="command",required=True)
    create=sub.add_parser("scaffold")
    create.add_argument("directory")
    create.add_argument("--plugin-id",required=True)
    desc=sub.add_parser("describe")
    desc.add_argument("factory")
    check=sub.add_parser("check")
    check.add_argument("manifest")
    check.add_argument("--fixture",required=True)
    args=parser.parse_args(argv)
    try:
        if args.command=="scaffold":
            result={"manifest":str(scaffold(args.directory,args.plugin_id))}
        elif args.command=="describe":
            result=describe(from_factory(args.factory),args.factory)
        else:
            result=verify_fixture(load_plugin(args.manifest),read_json(args.fixture))
        print(json.dumps(result))
        return 0
    except (ValueError,TypeError,KeyError,RuntimeError,PermissionError,OSError,ImportError,AttributeError):
        print("Plugin SDK command failed; check manifest, installed factory and fixture.",file=sys.stderr)
        return 1


if __name__=="__main__":
    raise SystemExit(main())
