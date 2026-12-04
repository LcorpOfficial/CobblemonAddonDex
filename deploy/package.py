"""Create an uploadable release without local source, caches or addon archives."""
import argparse
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

PROJECT = Path(__file__).resolve().parents[1]
DEFINITIONS_PACK = Path('addons/zz-lasers-dictionary-definitions')


def package(project, output):
    files = set(project.glob("*.py")) | set(project.glob("requirements*.txt"))
    files.update(path for name in ("README.md", "LICENSE", ".gitattributes", "site.example.toml")
                 if (path := project / name).is_file())
    for name in ('pack.mcmeta', 'data/laserdex/dex_dictionary/definitions.json'):
        path = project / DEFINITIONS_PACK / name
        if path.is_file():
            files.add(path)
    for folder in ("templates", "static", "deploy", "docs"):
        files.update(path for path in (project / folder).rglob("*")
                     if path.is_file() and "__pycache__" not in path.parts
                     and path.suffix != ".pyc" and not path.is_symlink())
    output.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        for path in sorted(files):
            if path.resolve() == output.resolve() or path.is_symlink():
                continue
            # Bash/systemd configs also work when packaging a Windows checkout.
            data = path.read_bytes()
            if path.suffix in {".sh", ".service", ".caddy"} or path.name == "environment":
                data = data.replace(b"\r\n", b"\n")
            archive.writestr(path.relative_to(project).as_posix(), data)
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path,
                        default=PROJECT / "dist/cobblemon-addon-dex.zip")
    args = parser.parse_args()
    print(package(PROJECT, args.output.resolve()))
