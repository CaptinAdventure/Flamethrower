import argparse
import shutil
from importlib.resources import files
from pathlib import Path


SKILLS = ("flamethrower-api", "flamethrower-inspect", "flamethrower-tasks", "flamethrower-workflow")


def install(project):
    project = Path(project).expanduser().resolve()
    if not project.is_dir():
        raise ValueError(f"Project directory does not exist: {project}")
    agents = project / ".agents"
    destination = agents / "skills"
    for path in (agents, destination):
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise ValueError(f"Expected a non-symlink directory: {path}")
    for name in SKILLS:
        target = destination / name
        if target.exists() or target.is_symlink():
            raise ValueError(f"Skill already exists; it was not overwritten: {target}")
    destination.mkdir(parents=True, exist_ok=True)
    source = files("flamethrower").joinpath("skill_bundle")

    def copy_tree(origin, target):
        target.mkdir()
        for item in origin.iterdir():
            if item.is_dir():
                copy_tree(item, target / item.name)
            else:
                with item.open("rb") as src, (target / item.name).open("xb") as dst:
                    shutil.copyfileobj(src, dst)

    for name in SKILLS:
        copy_tree(source.joinpath(name), destination / name)
    return destination


def main():
    parser = argparse.ArgumentParser(description="Install Flamethrower skills in a project without overwriting existing skills.")
    parser.add_argument("project", help="Project directory")
    args = parser.parse_args()
    try:
        destination = install(args.project)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Cannot install skills: {error}\n")
    print(f"Installed Flamethrower skills in {destination}")


if __name__ == "__main__":
    main()
