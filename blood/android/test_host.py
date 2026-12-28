"""Compile the real Android host and exercise Blood's packet on a JVM."""
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from generate import HERE, JAVA, generate


def main(producer):
    jdk = Path(os.environ["JAVA_HOME"]) / "bin"
    jar = Path(os.environ["ANDROID_HOME"]) / "platforms/android-36/android.jar"
    bridge = [HERE / "BloodMount.java", HERE / "BloodWire.java"]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        javac = [jdk / "javac", "-J-Xmx384m", "-J-XX:-UsePerfData", f"-J-Djava.io.tmpdir={tmp}"]
        subprocess.run([*javac, "-classpath", jar, "-d", root / "host",
                        *sorted(JAVA.glob("*.java")), *bridge], check=True)

        # The probe uses Java doubles only for Android-dependent endpoints.
        ids = root / "Ids.java"
        constants = re.findall(r"const (\w+): u32 = (\d+)u32", generate())
        ids.write_text("package com.longbridge.nsh;\nfinal class Ids {\n"
                       + "".join(f"static final int {k} = 0x{int(v):08x};\n" for k, v in constants)
                       + "}\n")
        subprocess.run([*javac, "-d", root / "test", ids, HERE / "tests/Probe.java", *bridge], check=True)
        packet = subprocess.check_output([producer])
        subprocess.run([jdk / "java", "-ea", "-XX:-UsePerfData", f"-Djava.io.tmpdir={tmp}",
                        "-cp", root / "test", "com.longbridge.nsh.Probe"], input=packet, check=True)
        print(f"Android host compiled, JVM probe accepted {len(packet)} bytes")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
