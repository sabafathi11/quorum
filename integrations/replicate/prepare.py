"""Stage existing, locally installed model files into ignored Cog build contexts."""
import argparse
import shutil
from tempfile import TemporaryDirectory
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent


def copy(src, dst):
    if not src.exists():
        raise SystemExit(f"Missing required file or directory: {src}")
    if src.is_dir():
        shutil.copytree(src, dst, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(".git", ".cache", "__pycache__", "*.pyc"))
    else:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def stage(args, target):
    for name in ("cog.yaml", "requirements.txt", "predict.py"):
        copy(HERE / args.model / name, target / name)
    if args.model == "sam":
        copy(args.sam_source / "sam3", target / "sam_source/sam3")
        copy(args.sam_source / "LICENSE", target / "sam_source/LICENSE")
        copy(ROOT / "plugins/sam/annotator/main.py", target / "annotator/main.py")
        copy(args.sam_checkpoint, target / "weights/sam3.1_multiplex_fp16.safetensors")
        for name in ("server.py", "model_handler.py"):
            copy(ROOT / "plugins/sam/service" / name, target / "service" / name)
    else:
        source = args.internvideo_dir / "source"
        for name in ("configs", "models", "utils", "demo_config.py",
                     "demo/utils.py", "demo/internvideo2_stage2_config.py", "UPSTREAM_LICENSE"):
            copy(source / name, target / "source" / name)
        copy(args.internvideo_dir / "weights/internvideo2_1b_stage2.pth", target / "weights/internvideo2_1b_stage2.pth")
        copy(args.internvideo_dir / "weights/bert-tokenizer", target / "weights/bert-tokenizer")
        copy(ROOT / "plugins/actions/service/server.py", target / "service/server.py")
        copy(ROOT / "plugins/actions/schema.py", target / "schema.py")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("model", choices=["sam", "internvideo"])
    p.add_argument("--sam-source", type=Path, default=Path.home() / "Arian/sam3")
    p.add_argument("--sam-checkpoint", type=Path, default=ROOT / "data/models/checkpoints/sam3.1_multiplex_fp16.safetensors")
    p.add_argument("--internvideo-dir", type=Path, default=ROOT / "data/models/internvideo2")
    args = p.parse_args()
    target = ROOT / "data/replicate-build" / args.model
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=f".{args.model}-", dir=target.parent) as tmp:
        staged = Path(tmp) / "build"
        stage(args, staged)
        # A failed copy leaves the previous build intact and clean restaging
        # removes files that no longer belong in the container.
        previous = Path(tmp) / "previous"
        if target.exists():
            target.rename(previous)
        try:
            staged.rename(target)
        except OSError:
            if previous.exists():
                previous.rename(target)
            raise
    print(target)


if __name__ == "__main__":
    main()
