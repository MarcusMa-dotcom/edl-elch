# PyInstaller-Bauanleitung für die Mac-App. Aufruf über packaging/build_mac.sh
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

datas = [("../edlelch/web", "edlelch/web")]
datas += collect_data_files("_sounddevice_data")
datas += collect_data_files("webview")
hidden = (collect_submodules("uvicorn") + collect_submodules("websockets") + collect_submodules("webview")
          + collect_submodules("atemwire") + collect_submodules("tallytapir") + ["edlelch.sim"])

a = Analysis(["launcher.py"], pathex=[".."], datas=datas, hiddenimports=hidden,
             excludes=["tkinter", "pytest", "PIL", "matplotlib"], noarchive=False)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="EDL-Elch", console=False,
          argv_emulation=False, target_arch=None)
coll = COLLECT(exe, a.binaries, a.datas, name="EDL-Elch")
app = BUNDLE(coll, name="EDL-Elch.app", icon=None, bundle_identifier="net.mcsteam.edlelch",
             version="0.1.0",
             info_plist={
                 "CFBundleDisplayName": "EDL-Elch",
                 "CFBundleShortVersionString": "0.1.0",
                 "NSHighResolutionCapable": True,
                 "LSMinimumSystemVersion": "12.0",
                 "NSMicrophoneUsageDescription":
                     "EDL-Elch liest den LTC-Timecode über den gewählten Audio-Eingang.",
                 "NSLocalNetworkUsageDescription":
                     "EDL-Elch empfängt Tally-Signale des Bildmischers aus dem lokalen Netzwerk.",
             })
