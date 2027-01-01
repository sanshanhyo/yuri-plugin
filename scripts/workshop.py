"""Generate an immutable catalog entry from a single GitHub submission."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys


class Pending(Exception):
    pass


def git(*args):
    return subprocess.check_output(["git", *args]).decode().strip()


def version(value):
    return tuple(map(int, value.split(".")))


def encode(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()


def checked_record(source, login, owner, index, owners):
    from declaration import SDK, SCHEMA, SEMVER, manifest, require, text, validate
    from jsonschema import Draft7Validator
    require(re.fullmatch("[a-zA-Z0-9-]{1,39}", login)
            and re.fullmatch("[1-9][0-9]{0,19}", owner), "无法验证投稿账号。")
    m = manifest(source)
    validate(m)
    key = m["id"].lower()
    existing = next((e for e in index["plugins"] if e["id"].lower() == key), None)
    pin = owners.get(key)
    require(not existing or pin, "此 ID 的作者登记需要维护者核实。")
    if pin:
        require(pin["id"] == m["id"] and pin["owner"] == owner, "该 ID 已由其他作者或不同大小写登记。")
        require(version(m["version"]) > version(pin["version"]), "请递增脚本的 X.Y.Z 版本号后再提交。")
    require(len(index["plugins"]) < 1000 or existing, "当前目录容量已满。")
    digest = hashlib.sha256(source).hexdigest()
    require(digest not in index["revoked"], "这个文件版本已撤销。")
    hooks = set(m["hooks"])
    category = "tools"
    if hooks & {"content", "comments", "filter", "commentMenu", "card", "videoMenu"}:
        category = "content"
    elif hooks & {"player", "button", "progress", "subtitle", "danmaku", "playerMenu"}:
        category = "playback"
    elif "widget" in hooks:
        category = "interface"
    category = m.get("category", category)
    require(isinstance(category, str) and category in {c["id"] for c in index["categories"]},
            "请使用工坊中已存在的分类 ID。")
    sdk = m.get("minSdk", SDK["minSdk"])
    require(isinstance(sdk, str) and SEMVER.fullmatch(sdk) and sdk == SDK["minSdk"],
            "当前审核器仅支持 Yuri SDK 1.0.0，可省略 minSdk。")
    path = f"plugins/{m['id']}/{m['version']}/main.lua"
    target = Path(path)
    require(not target.exists() and not target.is_symlink()
            and not any(parent.is_symlink() for parent in target.parents),
            "该插件版本的源码已存在或路径不可用。")
    if "description" in m:
        require(isinstance(m["description"], str), "description 必须是字符串。")
    if "changelog" in m:
        require(isinstance(m["changelog"], str), "changelog 必须是字符串。")
    platforms = m.get("platforms", ["android", "ios", "windows", "macos"])
    require(isinstance(platforms, list) and 1 <= len(platforms) <= 4
            and all(isinstance(p, str) for p in platforms), "请检查 platforms。")
    row = dict(id=m["id"], name=m["name"], version=m["version"], category=category,
               author=login, description=text(m.get("description") or m["name"], 256, "description"),
               minSdk=sdk, platforms=platforms,
               permissions=m.get("permissions", []), sha256=digest, path=path,
               changelog=text(m.get("changelog") or ("版本 " + m["version"] if pin else "首次发布"), 2048, "changelog"))
    # Validate the complete prospective index before consuming model quota.
    next_index = dict(index, revision=index["revision"] + 1,
                      plugins=[p for p in index["plugins"] if p is not existing] + [dict(row, commit="0" * 40)])
    require(Draft7Validator(SCHEMA).is_valid(next_index),
            "请检查平台名称、分类、版本和插件描述等工坊字段。")
    require(len(encode(next_index)) <= 1048576, "工坊目录已满，请联系维护者。")
    return row


def process(args):
    from declaration import require
    index_path, owners_path = Path("registry/index.json"), Path("registry/owners.json")
    index, owners = json.loads(index_path.read_bytes()), json.loads(owners_path.read_bytes())
    source = args.source.read_bytes()
    row = checked_record(source, args.author, args.owner, index, owners)
    receipt = {"approved": True, "owner": args.owner, "author": args.author,
               "run": os.environ["GITHUB_RUN_ID"], "sha256": row["sha256"],
               "record": hashlib.sha256(encode(row)).hexdigest()}
    if args.phase == "prepare":
        from reviewer import approve
        try:
            verdict = approve(source)
        except Exception:
            raise Pending from None
        if verdict is not True and verdict is not False:
            raise Pending
        require(verdict, "AI 审核未通过。请核对脚本行为、权限和功能描述，修改后重新投稿。")
        args.review.write_bytes(encode(receipt))
        return
    # A separate trusted job supplies the exact receipt produced above. The
    # contributor cannot choose this path or upload approval artifacts.
    require(args.review.read_bytes() == encode(receipt), "审核记录与当前投稿不一致，请重新提交。")
    path = Path(row["path"])
    require(not git("status", "--porcelain", "--untracked-files=no"), "发布工作目录有变动。")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as f:
        f.write(source)
    git("add", "--", row["path"])
    git("commit", "-q", "-m", f"Add reviewed source for {row['id']} {row['version']}", "--", row["path"])
    row["commit"] = git("rev-parse", "HEAD")
    index["plugins"] = [p for p in index["plugins"] if p["id"] != row["id"]] + [row]
    index["revision"] += 1
    owners[row["id"].lower()] = dict(id=row["id"], owner=args.owner, version=row["version"])
    index_path.write_bytes(encode(index))
    owners_path.write_bytes(encode(owners))
    git("add", "--", str(index_path), str(owners_path))
    git("commit", "-q", "-m", f"Index {row['id']} {row['version']}", "--", str(index_path), str(owners_path))


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="phase", required=True)
    sub.add_parser("probe")
    for name in ("prepare", "publish"):
        p = sub.add_parser(name)
        p.add_argument("--source", type=Path, required=True)
        p.add_argument("--owner", required=True)
        p.add_argument("--author", required=True)
        p.add_argument("--review", type=Path, required=True)
        p.add_argument("--feedback", type=Path)
    args = parser.parse_args()
    if args.phase == "probe":
        from reviewer import probe
        return 0 if probe() is True else 75
    from declaration import Rejected
    try:
        process(args)
        print("Review accepted." if args.phase == "prepare" else "Staged reviewed release.")
        return 0
    except Pending:
        code, message = 75, "待审。AI 审核暂不可用，投稿已保留，不会自动放行。"
    except Rejected as exc:
        code, message = 1, str(exc)
    except Exception:
        # No source excerpts, environment details, or provider output in job logs.
        code, message = 75, "待审。审核工具暂不能完成检查，未上架。"
    if args.feedback:
        args.feedback.write_text(message, encoding="utf-8")
    print(message, file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
