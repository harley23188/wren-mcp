"""Package the current Wren Context, optionally including a Docker image for a full deployment."""

import argparse
import json
import shutil
import tarfile
import tempfile
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

import yaml


def write_file(archive, source, name, *, compress=True):
    entry = ZipInfo.from_file(source, arcname=name)
    entry.create_system = 3
    entry.external_attr = 0o100644 << 16
    entry.compress_type = ZIP_DEFLATED if compress else ZIP_STORED
    with source.open("rb") as reader, archive.open(entry, "w") as writer:
        shutil.copyfileobj(reader, writer, 1024 * 1024)


def write_context(archive, root, prefix):
    for filename in ("wren_project.yml", "target/mdl.json"):
        write_file(archive, root / filename, prefix + filename)
    for filename in (
        "relationships.yml",
        "views.yml",
        "instructions.md",
        "queries.yml",
    ):
        source = root / filename
        if source.is_file():
            write_file(archive, source, prefix + filename)
    for name in ("models", "views", "cubes", "knowledge"):
        folder = root / name
        if folder.is_dir():
            archive.mkdir(prefix + name + "/", mode=0o755)
            for source in sorted(folder.rglob("*")):
                relative = source.relative_to(root)
                if any(part.startswith(".") for part in relative.parts):
                    continue
                if source.is_file() and source.suffix.lower() in {
                    ".yml",
                    ".yaml",
                    ".sql",
                    ".md",
                }:
                    if not source.resolve().is_relative_to(folder.resolve()):
                        raise ValueError(f"文件指向业务目录以外的位置：{relative}")
                    write_file(archive, source, prefix + relative.as_posix())
    archive.mkdir(prefix + ".wren/memory/", mode=0o755)


def deployment_name(compose, image_tar):
    image = yaml.safe_load(compose.read_text(encoding="utf-8"))["services"]["mcp"][
        "image"
    ]
    # docker save 会把省略的标签写为 :latest。
    image_name = image.rsplit("/", 1)[-1]
    repo_tag = image if ":" in image_name else f"{image}:latest"
    with tarfile.open(image_tar) as tar:
        manifests = json.load(tar.extractfile("manifest.json"))
        for manifest in manifests:
            if repo_tag in (manifest.get("RepoTags") or []):
                config = json.load(tar.extractfile(manifest["Config"]))
                label = image_name.rsplit(":", 1)[-1]
                return (
                    f"wren-deploy-{label}-{config['os']}-{config['architecture']}.zip"
                )
    raise ValueError(f"{image_tar.name} 中没有 compose.yaml 指定的镜像 {image}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--image-tar", type=Path, help="加入 docker save 导出的镜像，生成完整部署包"
    )
    args = parser.parse_args()
    root = Path.cwd()
    compose = root / "compose.yaml"
    if args.image_tar:
        output = root / deployment_name(compose, args.image_tar)
        prefix = "wren-deploy/"
    else:
        output = root / "wren-context.zip"
        prefix = ""

    with tempfile.NamedTemporaryFile(dir=root, delete=False) as temp:
        temporary = Path(temp.name)
    try:
        with ZipFile(temporary, "w") as archive:
            write_context(archive, root / "context", prefix + "context/")
            if args.image_tar:
                write_file(archive, compose, prefix + compose.name)
                write_file(
                    archive,
                    args.image_tar,
                    prefix + args.image_tar.name,
                    compress=False,
                )
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
    print(output)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, tarfile.TarError) as error:
        raise SystemExit(str(error)) from None
