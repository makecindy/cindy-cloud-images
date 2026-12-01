import os
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory
import unittest
import xml.etree.ElementTree as ET


DESKTOP_DIR = Path(__file__).resolve().parent
APPEARANCE_DIR = DESKTOP_DIR / "appearance"
INSTALL_APPEARANCE = DESKTOP_DIR / "install-appearance.sh"


class DesktopAppearanceTest(unittest.TestCase):
    def test_appearance_xml_channels_and_assets_are_valid(self):
        xml_files = sorted(APPEARANCE_DIR.glob("*.xml"))
        self.assertTrue(xml_files, "Expected XFCE channel defaults in desktop/appearance")
        for xml_file in xml_files:
            with self.subTest(file=xml_file.name):
                root = ET.parse(xml_file).getroot()
                self.assertEqual(root.tag, "channel")
                self.assertEqual(root.attrib.get("name"), xml_file.stem)

        desktop_root = ET.parse(APPEARANCE_DIR / "xfce4-desktop.xml").getroot()
        images = [
            prop.attrib["value"]
            for prop in desktop_root.iter("property")
            if prop.attrib.get("name") == "last-image"
        ]
        self.assertEqual(images, ["/usr/share/backgrounds/cindy-cloud/cindy-whisper.jpg"])
        self.assertTrue((APPEARANCE_DIR / Path(images[0]).name).is_file())

        panel_root = ET.parse(APPEARANCE_DIR / "xfce4-panel.xml").getroot()
        plugin_id_props = [
            prop for prop in panel_root.iter("property") if prop.attrib.get("name") == "plugin-ids"
        ]
        self.assertEqual(len(plugin_id_props), 1)
        plugin_ids = [int(value.attrib["value"]) for value in plugin_id_props[0].findall("value")]
        self.assertTrue(plugin_ids)
        self.assertEqual(len(plugin_ids), len(set(plugin_ids)))
        plugins_section = next(
            prop for prop in panel_root.findall("property") if prop.attrib.get("name") == "plugins"
        )
        defined_plugins = [prop.attrib["name"] for prop in plugins_section.findall("property")]
        self.assertEqual(len(defined_plugins), len(set(defined_plugins)))
        self.assertEqual(set(defined_plugins), {f"plugin-{plugin_id}" for plugin_id in plugin_ids})

        pinned = [
            value.attrib["value"]
            for prop in plugins_section.iter("property")
            if prop.attrib.get("name") == "items"
            for value in prop.findall("value")
        ]
        self.assertEqual(len(pinned), len(set(pinned)))
        self.assertEqual(
            set(pinned),
            {
                "/usr/local/share/cindy-cloud-desktop/cindy.desktop",
                "/usr/share/applications/google-chrome.desktop",
                "/usr/share/applications/xfce4-file-manager.desktop",
                "/usr/share/applications/xfce4-terminal-emulator.desktop",
            },
        )

    def test_appearance_seed_installs_all_channels_and_preserves_user_edits(self):
        script_text = INSTALL_APPEARANCE.read_text()
        _, start, rest = script_text.partition("<<'SEED'\n")
        seed_script, end, _ = rest.partition("\nSEED\n")
        self.assertTrue(start and end, "install-appearance.sh must define the SEED block")

        expected_channels = {path.stem for path in APPEARANCE_DIR.glob("*.xml")}
        with TemporaryDirectory() as temp:
            home = Path(temp) / "home"
            home.mkdir()
            env = dict(os.environ, HOME=str(home))

            subprocess.run(
                ["bash", "-s", "--", str(APPEARANCE_DIR)],
                input=seed_script,
                text=True,
                check=True,
                env=env,
            )
            channels_dir = home / ".config/xfce4/xfconf/xfce-perchannel-xml"
            seeded = {path.stem for path in channels_dir.glob("*.xml")}
            self.assertEqual(seeded, expected_channels)
            for name in expected_channels:
                seeded_file = channels_dir / f"{name}.xml"
                self.assertEqual(stat.S_IMODE(seeded_file.stat().st_mode), 0o600)
                self.assertEqual(seeded_file.read_text(), (APPEARANCE_DIR / f"{name}.xml").read_text())

            custom = "<channel name=\"xsettings\" version=\"1.0\"/>\n"
            (channels_dir / "xsettings.xml").write_text(custom)
            subprocess.run(
                ["bash", "-s", "--", str(APPEARANCE_DIR)],
                input=seed_script,
                text=True,
                check=True,
                env=env,
            )
            self.assertEqual((channels_dir / "xsettings.xml").read_text(), custom)


if __name__ == "__main__":
    unittest.main()
