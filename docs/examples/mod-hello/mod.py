#!/usr/bin/env python3
"""Example customization: a small label in the corner of one QML screen.

It contains no text of the firmware's: the file to change is named by you, and the label is put
before that file's last closing brace (inside its outermost item).  To try it:

    mkdir custom/hello && cp docs/examples/mod-hello/mod.py custom/hello/
    HELLO_QML=app/share/<application>/qml/<file>.qml make      # without HELLO_QML it lists the candidates
    MODS=hello ./start.sh

For the home screen the file is app/share/AppHomeScreen/qml_eco3.0/HomeScreen/QHMI_HomeScreenMain_Advanced.qml
(docs/NOTES.md, "The UI is QML on disk"); with it the label appears at the bottom right of the
home screen.  While the unit runs, tools/modlive.sh hello AppHomeScreen loads a rebuilt mod
without a restart.  A file that is not the one a screen uses, or whose outermost item is not a
visual item, shows nothing; pick another file then.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "tools"))
from modkit import Mod

mod = Mod(sys.argv)
target = os.environ.get("HELLO_QML")
if not target:
    print("  hello: name a QML file with HELLO_QML=<path>; the firmware has, for example:")
    for path in mod.files("app/share/*/qml*/*.qml")[:20]:
        print("    " + path)
else:
    mod.edit(target).append_in_root('''
    Rectangle {                                   // added by the example mod "hello"
        anchors { right: parent.right; bottom: parent.bottom; margins: 12 }
        width: label.width + 24; height: label.height + 12; radius: 6; z: 10000
        color: "#c0202020"
        Text { id: label; anchors.centerIn: parent; text: "hello from a mod"; color: "white"; font.pixelSize: 24 }
    }
''')
mod.write()
