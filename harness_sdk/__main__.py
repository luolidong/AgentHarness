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
    pack=sub.add_parser("pack",help="Package a standalone pure-Python plugin")
    pack.add_argument("package")
    pack.add_argument("manifest")
    pack.add_argument("archive")
    sign=sub.add_parser("sign",help="Sign a bundle descriptor offline with an Ed25519 private key")
    sign.add_argument("archive")
    sign.add_argument("manifest")
    sign.add_argument("private_key")
    sign.add_argument("descriptor")
    sign.add_argument("signature")
    signed=sub.add_parser("check-signed",help="Verify signature and run contract fixtures in isolated processes")
    for name in ("archive","descriptor","signature","public_key"):
        signed.add_argument(name)
    signed.add_argument("--fixture",required=True)
    signed.add_argument("--restricted",action="store_true",help="Require Linux restricted execution")
    args=parser.parse_args(argv)
    try:
        if args.command=="scaffold":
            result={"manifest":str(scaffold(args.directory,args.plugin_id))}
        elif args.command=="describe":
            result=describe(from_factory(args.factory),args.factory)
        elif args.command=="pack":
            from harness_sdk.signed import pack_bundle
            pack_bundle(args.package,args.manifest,args.archive)
            result={"status":"packed"}
        elif args.command=="sign":
            from harness_sdk.signed import sign_bundle
            sign_bundle(args.archive,args.manifest,args.private_key,args.descriptor,args.signature)
            result={"status":"signed"}
        elif args.command=="check-signed":
            from harness_sdk.signed import load_signed_plugin,ExecutionLimits
            plugin=load_signed_plugin(args.archive,args.descriptor,args.signature,args.public_key,
                limits=ExecutionLimits(sandbox="restricted" if args.restricted else "process"))
            result=verify_fixture(plugin,read_json(args.fixture))
        else:
            result=verify_fixture(load_plugin(args.manifest),read_json(args.fixture))
        print(json.dumps(result))
        return 0
    except (ValueError,TypeError,KeyError,RuntimeError,PermissionError,OSError,ImportError,AttributeError):
        print("Plugin SDK command failed; check manifest, installed factory and fixture.",file=sys.stderr)
        return 1


if __name__=="__main__":
    raise SystemExit(main())
