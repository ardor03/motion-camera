"""Build a sideloadable APK with JDK 17+ and Android SDK platform/build-tools 35."""
import argparse
import os
from pathlib import Path
import subprocess
import tempfile
import zipfile


def run(*args):
    subprocess.run(list(map(str, args)), check=True)


def main():
    root = Path(__file__).resolve().parent
    sdk = Path(os.environ.get("ANDROID_HOME", "."))
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--platform", type=Path, default=sdk / "platforms/android-35/android.jar")
    p.add_argument("--tools", type=Path, default=sdk / "build-tools/35.0.0")
    p.add_argument("--keystore", type=Path, default=root / ".local/debug.p12")
    p.add_argument("--output", type=Path, default=root / "MotionCamera.apk")
    args = p.parse_args()
    tools, android = args.tools.resolve(), args.platform.resolve()
    suffix = ".exe" if os.name == "nt" else ""
    args.keystore.parent.mkdir(exist_ok=True, parents=True)
    if not args.keystore.exists():
        run("keytool", "-genkeypair", "-alias", "androiddebugkey", "-keyalg", "RSA", "-keysize", "2048",
            "-validity", "10000", "-dname", "CN=Motion Camera development",
            "-keystore", args.keystore, "-storepass", "android", "-keypass", "android")
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        classes = d/"classes"
        classes.mkdir()
        run("javac", "--release", "8", "-encoding", "UTF-8", "-classpath", android,
            "-d", classes, *sorted((root/"src").glob("*.java")))
        compiled = d/"classes.jar"
        with zipfile.ZipFile(compiled,"w") as jar:
            for file in classes.rglob("*.class"):
                jar.write(file,file.relative_to(classes))
        run("java","-cp",tools/"lib/d8.jar","com.android.tools.r8.D8","--min-api","26",
            "--lib",android,"--output",d,compiled)
        apk = d/"app.apk"
        run(tools/("aapt2"+suffix),"link","-I",android,"--manifest",root/"AndroidManifest.xml",
            "--version-code","1","--version-name","1.0","-o",apk)
        with zipfile.ZipFile(apk,"a") as out:
            out.write(d/"classes.dex","classes.dex")
        run(tools/("zipalign"+suffix),"-f","4",apk,d/"aligned.apk")
        signer = tools/"lib/apksigner.jar"
        run("java","-jar",signer,"sign","--ks",args.keystore,"--ks-pass","pass:android",
            "--v4-signing-enabled","false","--out",args.output,d/"aligned.apk")
        run("java","-jar",signer,"verify","--verbose",args.output)
    print(args.output.resolve())


if __name__ == "__main__":
    main()
