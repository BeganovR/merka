#!/usr/bin/env python3
import argparse
import os
import secrets
import subprocess
import zipfile
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("--sdk", type=Path, required=True)
parser.add_argument("--output", type=Path, required=True)
parser.add_argument("--signing-dir", type=Path, required=True)
parser.add_argument("--debug", action="store_true")
args = parser.parse_args()
root = Path(__file__).resolve().parent
os.umask(0o077)
tools = args.sdk / "build-tools" / "35.0.0"
platform = args.sdk / "platforms/android-35/android.jar"
if not tools.exists() and (args.sdk / "android-15").is_dir():
    tools = args.sdk / "android-15"
    platform = args.sdk / "android-35/android.jar"
if not platform.exists() or not (tools / "apksigner").exists():
    parser.error("Нужны Android SDK Platform 35 и Build Tools 35.0.0")
args.output.mkdir(parents=True, exist_ok=True)
args.signing_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
if args.signing_dir.resolve().is_relative_to(root.parent) or args.signing_dir.stat().st_mode & 0o077:
    parser.error("Укажите закрытый каталог для подписи за пределами репозитория (права 0700)")
classes = args.output / "classes"
classes.mkdir(exist_ok=True)
unsigned = args.output / "unsigned.apk"
manifest = args.output / "AndroidManifest.xml"
manifest.write_text((root / "AndroidManifest.xml").read_text().replace('android:debuggable="false"', 'android:debuggable="true"') if args.debug else (root / "AndroidManifest.xml").read_text())
resources = args.output / "resources.zip"
subprocess.run([str(tools / "aapt2"), "compile", "--dir", str(root / "res"), "-o", str(resources)], check=True)
subprocess.run([str(tools / "aapt2"), "link", "--manifest", str(manifest), "-I", str(platform), "--java", str(args.output), "-o", str(unsigned), str(resources)], check=True)
subprocess.run(["javac", "-source", "8", "-target", "8", "-classpath", str(platform), "-d", str(classes), str(args.output / "app/merka/bridge/R.java"), *map(str, root.glob("src/**/*.java"))], check=True)
subprocess.run([str(tools / "d8"), "--min-api", "26", "--lib", str(platform), "--output", str(args.output), *map(str, classes.rglob("*.class"))], check=True)
with zipfile.ZipFile(unsigned, "a") as archive:
    archive.write(args.output / "classes.dex", "classes.dex")
aligned = args.output / "aligned.apk"
subprocess.run([str(tools / "zipalign"), "-f", "4", str(unsigned), str(aligned)], check=True)
password_path = args.signing_dir / "signing-password"
keystore = args.signing_dir / "alarm-bridge.keystore"
if not password_path.exists():
    password_path.write_text(secrets.token_urlsafe(32))
    password_path.chmod(0o600)
env = dict(os.environ, FOODBOT_SIGNING_PASSWORD=password_path.read_text())
if not keystore.exists():
    subprocess.run(["keytool", "-genkeypair", "-keystore", str(keystore), "-storepass:env", "FOODBOT_SIGNING_PASSWORD", "-keypass:env", "FOODBOT_SIGNING_PASSWORD", "-alias", "foodbot", "-keyalg", "RSA", "-keysize", "2048", "-validity", "3650", "-dname", "CN=Merka Android"], env=env, check=True)
    keystore.chmod(0o600)
apk = args.output / "merka.apk"
subprocess.run([str(tools / "apksigner"), "sign", "--ks", str(keystore), "--ks-pass", "env:FOODBOT_SIGNING_PASSWORD", "--out", str(apk), str(aligned)], env=env, check=True)
subprocess.run([str(tools / "apksigner"), "verify", str(apk)], check=True)
print(apk)
