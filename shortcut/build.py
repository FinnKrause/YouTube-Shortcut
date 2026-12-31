#!/usr/bin/env python3
"""Builds the importable FK-YT-Download shortcut. Needs a Mac, because Apple's signing tool does.

Reads API_TOKEN and PUBLIC_URL from ../.env and writes FK-YT-Download.shortcut next to this file.
The file contains the token, so only share it with people who may use the service.
"""

import argparse
import plistlib
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
NAME = "FK-YT-Download"  # Also the Photos album and the Files folder.
HANDOFF = "fkyt "        # Marks a run that was already handed over to the Shortcuts app.
QUALITIES = [("1080p", "1080"), ("720p", "720"), ("480p", "480"), ("Audio only", "audio")]
SLOT = "\ufffc"          # Shortcuts' placeholder for a variable inside text.


# --- Values ----------------------------------------------------------------

def output(action: dict, name: str) -> dict:
    return {"Type": "ActionOutput", "OutputUUID": action["WFWorkflowActionParameters"]["UUID"],
            "OutputName": name}


def variable(name: str) -> dict:
    return {"Type": "Variable", "VariableName": name}


def text(*parts) -> dict:
    """Text made of plain strings and variables."""
    string, attachments = "", {}
    for part in parts:
        if isinstance(part, dict):
            # Positions are counted in UTF-16 units.
            attachments[f"{{{len(string.encode('utf-16-le')) // 2}, 1}}"] = part
            string += SLOT
        else:
            string += part
    return {"Value": {"string": string, "attachmentsByRange": attachments},
            "WFSerializationType": "WFTextTokenString"}


def attach(ref: dict) -> dict:
    return {"Value": ref, "WFSerializationType": "WFTextTokenAttachment"}


def dictionary(**items) -> dict:
    rows = [{"WFItemType": 0, "WFKey": text(k), "WFValue": v} for k, v in items.items()]
    return {"Value": {"WFDictionaryFieldValueItems": rows},
            "WFSerializationType": "WFDictionaryFieldValue"}


# --- Actions ---------------------------------------------------------------

class Workflow:
    def __init__(self):
        self.actions = []

    def add(self, identifier: str, **parameters) -> dict:
        parameters.setdefault("UUID", str(uuid.uuid4()).upper())
        action = {"WFWorkflowActionIdentifier": f"is.workflow.actions.{identifier}",
                  "WFWorkflowActionParameters": parameters}
        self.actions.append(action)
        return action

    def set(self, name: str, ref: dict) -> dict:
        self.add("setvariable", WFVariableName=name, WFInput=attach(ref))
        return variable(name)

    def value(self, key: str, source: dict) -> dict:
        action = self.add("getvalueforkey", WFGetDictionaryValueType="Value",
                          WFDictionaryKey=key, WFInput=attach(source))
        return output(action, "Dictionary Value")

    def request(self, url: dict, token: dict, **extra) -> dict:
        action = self.add("downloadurl", WFURL=url, ShowHeaders=True,
                          WFHTTPHeaders=dictionary(Authorization=text("Bearer ", token)),
                          **{"WFHTTPMethod": "GET", **extra})
        return output(action, "Contents of URL")

    def alert(self, title: str, message: dict):
        self.add("alert", WFAlertActionTitle=title, WFAlertActionMessage=message,
                 WFAlertActionCancelButtonShown=False)

    def notify(self, message: dict):
        self.add("notification", WFNotificationActionTitle=NAME, WFNotificationActionBody=message,
                 WFNotificationActionSound=False)

    def stop(self):
        self.add("exit")

    # Blocks: open one, then call otherwise()/end() with the returned group.
    def when(self, ref: dict, condition: int, string: str) -> str:
        # Always compare the output of a Text action. For values of unknown type, such as those
        # from Get Dictionary Value, Shortcuts drops the comparison text on import.
        plain = output(self.add("gettext", WFTextActionText=text(ref)), "Text")
        group = str(uuid.uuid4()).upper()
        self.add("conditional", GroupingIdentifier=group, WFControlFlowMode=0,
                 WFInput={"Type": "Variable", "Variable": attach(plain)},
                 WFCondition=condition, WFConditionalActionString=string)
        return group

    def otherwise(self, group: str):
        self.add("conditional", GroupingIdentifier=group, WFControlFlowMode=1)

    def end(self, group: str, kind: str = "conditional"):
        self.add(kind, GroupingIdentifier=group, WFControlFlowMode=2)


IS, BEGINS_WITH = 4, 8


def build(public_url: str, token: str, handoff: bool) -> dict:
    w = Workflow()
    w.add("comment", WFCommentActionText=(
        "Downloads a YouTube video through your own server.\n"
        f"Videos go to the Photos album {NAME}, audio to the {NAME} folder in Files.\n"
        "This shortcut contains your secret token. Only share it with people you trust."))

    server_index = len(w.actions)
    server = w.set("Server", output(w.add("gettext", WFTextActionText=public_url), "Text"))
    secret = w.set("Token", output(w.add("gettext", WFTextActionText=token), "Text"))
    link = w.set("Link", output(
        w.add("gettext", WFTextActionText=text({"Type": "ExtensionInput"})), "Text"))

    if handoff:
        # The share sheet has little memory, so large files need the Shortcuts app itself.
        group = w.when(link, BEGINS_WITH, HANDOFF)
        w.otherwise(group)
        encoded = output(w.add("urlencode", WFEncodeMode="Encode", WFInput=text(link)),
                         "URL Encoded Text")
        w.add("openurl", WFInput=text(
            f"shortcuts://run-shortcut?name={NAME}&input=text&text={HANDOFF.strip()}%20", encoded))
        w.stop()
        w.end(group)

    # Quality menu
    menu = str(uuid.uuid4()).upper()
    w.add("choosefrommenu", GroupingIdentifier=menu, WFControlFlowMode=0,
          WFMenuPrompt="Which quality?", WFMenuItems=[title for title, _ in QUALITIES])
    for title, value in QUALITIES:
        w.add("choosefrommenu", GroupingIdentifier=menu, WFControlFlowMode=1, WFMenuItemTitle=title)
        w.set("Quality", output(w.add("gettext", WFTextActionText=value), "Text"))
    w.end(menu, "choosefrommenu")
    quality = variable("Quality")

    # Start the download
    created = w.request(text(server, "/jobs"), secret, WFHTTPMethod="POST", WFHTTPBodyType="JSON",
                        WFJSONValues=dictionary(url=text(link), quality=text(quality)))
    group = w.when(w.value("status", created), IS, "working")
    w.otherwise(group)
    w.alert("Could not start", text("The server said: ", w.value("message", created)))
    w.stop()
    w.end(group)
    job = w.set("Job", w.value("id", created))
    w.set("Step", w.value("step", created))
    w.notify(text("Looking up the video. Keep Shortcuts open."))

    # Ask until finished. The server answers when it has a new status text, or after 20 seconds.
    loop = str(uuid.uuid4()).upper()
    w.add("repeat.count", GroupingIdentifier=loop, WFControlFlowMode=0, WFRepeatCount=200)
    state = w.request(text(server, "/jobs/", job, "?seen=", variable("Step")), secret)
    status = w.value("status", state)

    news = w.when(w.value("news", state), IS, "yes")
    w.set("Step", w.value("step", state))
    w.notify(text(w.value("text", state)))
    w.end(news)

    done = w.when(status, IS, "done")
    filename = w.set("Filename", w.value("filename", state))
    file = w.request(text(server, "/jobs/", job, "/file"), secret)
    audio = w.when(quality, IS, "audio")
    w.add("documentpicker.save", WFInput=attach(file), WFAskWhereToSave=False,
          WFFileDestinationPath=text(f"{NAME}/", filename), WFSaveFileOverwrite=True)
    w.otherwise(audio)
    w.add("savetocameraroll", WFInput=attach(file), WFCameraRollSelectedGroup=NAME)
    w.end(audio)
    w.notify(text("Saved: ", filename))
    w.stop()
    w.end(done)

    failed = w.when(status, IS, "error")
    w.alert("Download failed", text(w.value("message", state)))
    w.stop()
    w.end(failed)

    w.add("delay", WFDelayTime=1)
    w.end(loop, "repeat.count")
    w.alert("Still not finished", text("The server did not finish in time. Please try again later."))

    questions = [] if public_url else [{
        "ActionIndex": server_index, "Category": "Parameter", "ParameterKey": "WFTextActionText",
        "DefaultValue": "https://",
        "Text": "Address of your download server, starting with https:// and without a slash at the end"}]

    return {
        "WFWorkflowName": NAME,
        "WFWorkflowActions": w.actions,
        "WFWorkflowClientVersion": "2700.0.4",
        "WFWorkflowMinimumClientVersion": 900,
        "WFWorkflowMinimumClientVersionString": "900",
        "WFWorkflowIcon": {"WFWorkflowIconGlyphNumber": 59693,
                           "WFWorkflowIconStartColor": 4282601983},
        "WFWorkflowImportQuestions": questions,
        "WFWorkflowTypes": ["ActionExtension"],
        "WFWorkflowInputContentItemClasses": ["WFURLContentItem", "WFStringContentItem"],
        "WFWorkflowOutputContentItemClasses": [],
        "WFWorkflowHasShortcutInputVariables": True,
        # Started without the share sheet, it uses a copied link.
        "WFWorkflowNoInputBehavior": {"Name": "WFWorkflowNoInputBehaviorGetClipboard",
                                      "Parameters": {}},
    }


def read_env(path: Path) -> dict:
    if not path.exists():
        sys.exit("No .env found. Run ./setup.sh first.")
    pairs = (line.split("=", 1) for line in path.read_text().splitlines()
             if "=" in line and not line.lstrip().startswith("#"))
    return {key.strip(): value.strip().strip("\"'") for key, value in pairs}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-handoff", action="store_true",
                        help="stay in the share sheet; smoother, but large videos may fail")
    parser.add_argument("--anyone", action="store_true",
                        help="sign for everyone instead of only you and people who have you in "
                             "their contacts; needs a fully working iCloud on this Mac")
    args = parser.parse_args()

    env = read_env(HERE.parent / ".env")
    token, url = env.get("API_TOKEN", ""), env.get("PUBLIC_URL", "").rstrip("/")
    if len(token) < 32:
        sys.exit("API_TOKEN in .env is missing or too short.")
    if url and not url.startswith("https://"):
        sys.exit("PUBLIC_URL must start with https://, or the token would travel unencrypted.")

    target = HERE / f"{NAME}.shortcut"
    with tempfile.TemporaryDirectory() as tmp:
        unsigned = Path(tmp) / target.name
        unsigned.write_bytes(plistlib.dumps(build(url, token, not args.no_handoff),
                                            fmt=plistlib.FMT_BINARY))
        result = subprocess.run(["shortcuts", "sign", "--mode",
                                 "anyone" if args.anyone else "people-who-know-me",
                                 "--input", str(unsigned), "--output", str(target)], capture_output=True, text=True)
    if result.returncode or not target.exists():
        sys.exit(f"Signing failed: {result.stderr.strip()}")
    target.chmod(0o600)
    print(f"Created {target}")
    print(f"Server: {url or 'asked for when the shortcut is imported'}")


if __name__ == "__main__":
    main()
