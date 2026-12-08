#!/usr/bin/python3
# -*- coding: utf-8 -*-

# Rongzhong Li
# Petoi LLC
# May.22nd, 2022

import tkinter.font as tkFont
import copy
from tkinter.filedialog import asksaveasfile, askopenfilename
from tkinter.colorchooser import askcolor
import re
import json
import base64
import time
import threading
from tkinter import ttk
import os
os.environ["PETOI_SHOW_GUI"] = "1"
from PetoiRobot import *

try:
    import websocket
except ImportError:
    websocket = None

language = languageList['English']

_RE_IPV4_WIFI = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


def _sanitize_ipv4_address(text):
    if not text:
        return ""
    m = _RE_IPV4_WIFI.search(str(text).strip())
    return m.group(0) if m else ""


def _wire_payload_to_ws_command(payload):
    if not payload:
        return None
    if b"~" in payload or payload.startswith(b"K"):
        return "b64:" + base64.b64encode(payload).decode("ascii")
    try:
        s = payload.decode("utf-8").rstrip("\n").rstrip("\r")
        if s and all(ord(c) < 128 for c in s):
            return s
    except Exception:
        pass
    return "b64:" + base64.b64encode(payload).decode("ascii")


_WS_BANNER_KEYS = ("results", "result", "output", "stdout", "message", "logs", "lines", "text", "reply", "data")


def _extract_ws_banner_text(payload):
    """Collect board banner text from ESP WebSocket JSON (field names vary by firmware builds)."""
    if not isinstance(payload, dict):
        return ""
    chunks = []
    for key in _WS_BANNER_KEYS:
        val = payload.get(key)
        if val is None:
            continue
        if isinstance(val, list):
            piece = "\n".join(str(x) for x in val).strip()
            if piece:
                chunks.append(piece)
        elif isinstance(val, dict):
            try:
                piece = json.dumps(val, ensure_ascii=False).strip()
            except Exception:
                piece = str(val).strip()
            if piece:
                chunks.append(piece)
        else:
            piece = str(val).strip()
            if piece:
                chunks.append(piece)
    if chunks:
        return "\n".join(chunks).strip()
    try:
        return json.dumps(payload, ensure_ascii=False)
    except Exception:
        return ""

def _looks_like_board_banner_fragment(text):
    if not text or not isinstance(text, str):
        return False
    u = text.upper()
    return any(k in u for k in ("NYBBLE", "BITTLE", "DOF16", "CHERO", "MINI", "PETOI", "OPENCAT"))


class SkillComposerWSClient:
    """OpenCat ESP32 WebSocket client (same wire format as cpgTuner_simple.py, ws://host:81)."""

    def __init__(self, ip_address, port=81):
        self.ip_address = ip_address
        self.port = port
        self.ws = None
        self.is_connected = False
        self.url = f"ws://{ip_address}:{port}"
        self.connection_timeout = 3

    def connect(self):
        if websocket is None:
            return False
        try:
            if self.ws:
                try:
                    self.ws.close()
                except Exception:
                    pass
                self.ws = None
            self.ws = websocket.create_connection(
                self.url,
                timeout=self.connection_timeout,
                header={"User-Agent": "SkillComposer/1.0"},
            )
            self.is_connected = True
            logger.info(f"WebSocket connected: {self.url}")
            return True
        except Exception as e:
            logger.info(f"WebSocket connect failed: {e}")
            self.is_connected = False
            self.ws = None
            return False

    def disconnect(self):
        self.is_connected = False
        if self.ws:
            try:
                self.ws.close()
            except Exception:
                pass
            self.ws = None

    def _command_timeout(self, command):
        if not isinstance(command, str):
            return 5
        if command.startswith("?"):
            return 18
        if command.startswith("b64:Q") or (command.startswith("B ") and len(command.split(" ")) > 10):
            return 120
        if command.startswith("b64:") and len(command) > 100:
            return 30
        if command.startswith("b64:"):
            return 15
        return 5

    def send_command(self, command):
        """Send one OpenCat command over WebSocket. Returns result text, '' if OK with no body, False on failure."""
        if websocket is None:
            return False
        if not self.is_connected or not self.ws:
            if not self.connect():
                return False
        timeout_sec = self._command_timeout(command)
        is_query_like = isinstance(command, str) and command.lstrip().startswith("?")
        try:
            task_id = str(int(time.time() * 1000))
            message = {
                "type": "command",
                "taskId": task_id,
                "commands": [command],
                "timestamp": int(time.time() * 1000),
            }
            self.ws.send(json.dumps(message))
            recv_timeout = min(max(3, timeout_sec), 20)
            self.ws.settimeout(recv_timeout)
            max_iters = 24 if is_query_like else 8
            for _ in range(max_iters):
                try:
                    raw = self.ws.recv()
                except Exception:
                    return ""
                blob_raw = raw if isinstance(raw, str) else raw.decode("utf-8", errors="replace")
                try:
                    data = json.loads(blob_raw)
                except json.JSONDecodeError:
                    if is_query_like and blob_raw.strip():
                        bs = blob_raw.strip()
                        if _looks_like_board_banner_fragment(bs) or (len(bs) > 40 and ("Board" in bs or ":" in bs)):
                            logger.debug(f"WiFi '?': plain-text frame (<100 chars excerpt): {bs[:320]!r}")
                            return bs
                    continue
                rtype = data.get("type")
                if rtype in ("connected", "heartbeat"):
                    continue

                # PetoiWebCoding js/petoi_async_client.js handleMessage: replies use taskId + status
                # (running → progress, completed → message.results, error → fail) — not necessarily type:"response".
                tid_in = data.get("taskId")
                if tid_in is not None and str(tid_in) == str(task_id):
                    st = (data.get("status") or "").lower()
                    if st == "running":
                        continue
                    if st == "error":
                        return False
                    if st == "completed":
                        results = data.get("results")
                        if isinstance(results, list) and len(results) > 0:
                            out = "\n".join(str(x) for x in results)
                            if is_query_like and len(out) < 400:
                                logger.debug(f"WiFi '?' WS completed excerpt: {out[:320]!r}")
                            return out
                        if isinstance(results, str) and results.strip():
                            return results.strip()
                        text = _extract_ws_banner_text(data)
                        if text.strip():
                            return text
                        return ""

                # Alternate / older protocol: type == "response"
                if rtype == "response":
                    if tid_in is not None and str(tid_in) != str(task_id):
                        continue
                    st = (data.get("status") or "").lower()
                    if st in ("error", "failed"):
                        return False
                    text = _extract_ws_banner_text(data)
                    if text:
                        if is_query_like and len(text) < 400:
                            logger.debug(f"WiFi '?' WS response excerpt: {text[:320]!r}")
                        return text
                    return ""
            return ""
        except Exception as e:
            logger.info(f"WebSocket send_command error: {e}")
            self.is_connected = False
            return False


def txt(key):
    return language.get(key, textEN[key])
    
def rgbtohex(r, g, b):
    return f'#{r:02x}{g:02x}{b:02x}'

sixAxisNames = ['Yaw', 'Pitch', 'Roll', 'Spinal', 'Height', 'Sideway']
dialTable = {'Connect': 'Connected', 'Servo': 'p', 'Gyro': 'G', 'Random': 'z'}
tipDial = ['tipConnect', 'tipServo', 'tipGyro', 'tipRandom']
labelSkillEditorHeader = ['Repeat', 'Set', 'Step', 'Trig', 'Angle', 'Delay', 'Note', 'Del', 'Add']
tipSkillEditor = ['tipRepeat', 'tipSet', 'tipStep',  'tipTrig', 'tipTrigAngle','tipDelay', 'tipNote', 'tipDel', 'tipAdd', ]
cLoop, cSet, cStep,  cTrig, cAngle, cDelay, cNote, cDel, cAdd = range(len(labelSkillEditorHeader))

axisDisable = {
    'Nybble': [0, 5],
    'Bittle': [0, 5],
    # 'BittleX': [0, 5],
    'BittleX+Arm': [0, 5],
    'DoF16' : [],
    'Chero' : [],
    'Quaddle' : []
}

jointConfig = {
    'Nybble': '><',
    'Bittle': '>>',
    'DoF16': '>>',
    'Chero': '>>',
    'Quaddle': '>>'
}
triggerAxis = {
    0: 'None',
    1: 'Pitch',
    -1: '-Pitch',
    2: 'Roll',
    -2: '-Roll',
}

BittleRWinSet = {
    "sliderW": 380,           # The width of the slider rail corresponding to joint numbers 0 to 3
    "sixW": 10,               # The width of six IMU Axis Names lable
    "rowUnbindButton": 12,   # The row number where the unbind button is located
    "rowJoint1": 2,          # The row number of the label with joint number 2 and 3
    "sliderLen": 260,        # The length of the slider rail corresponding to joint numbers 4 to 15
    "rSpan": 4,              # The number of rows occupied by the slider rail corresponding to joint numbers 4 to 15
    "rowJoint2": 4,          # The row number of the label with joint number 4 or 15 is located
    "rowFrameImu": 13,       # The row number of the IMU button frame is located
    "imuSliderLen": 220,     # The length of the IMU slider rail
    "schedulerHeight": 580,  # The height of action frame scheduler
    "rowFrameImage": 5,      # The row number of the image frame is located
    "imgWidth": 320,         # The width of image
    "imgRowSpan": 7          # The number of lines occupied by the image frame
}

BittleRMacSet = {
    "sliderW": 300,           # The width of the slider rail corresponding to joint numbers 0 to 3
    "sixW": 10,               # The width of six IMU Axis Names lable
    "rowUnbindButton": 10,   # The row number where the unbind button is located
    "rowJoint1": 2,          # The row number of the label with joint number 2 and 3
    "sliderLen": 185,        # The length of the slider rail corresponding to joint numbers 4 to 15
    "rSpan": 5,              # The number of rows occupied by the slider rail corresponding to joint numbers 4 to 15
    "rowJoint2": 4,          # The row number of the label with joint number 4 or 15 is located
    "rowFrameImu": 12,       # The row number of the IMU button frame is located
    "imuSliderLen": 125,     # The length of the IMU slider rail
    "schedulerHeight": 360,  # The height of action frame scheduler
    "rowFrameImage": 5,      # The row number of the image frame is located
    "imgWidth": 200,         # The width of image
    "imgRowSpan": 5          # The number of lines occupied by the image frame
}

RegularWinSet = {
    "sliderW": 320,
    "sixW": 6,
    "rowUnbindButton": 5,
    "rowJoint1": 11,
    "sliderLen": 150,
    "rSpan": 3,
    "rowJoint2": 2,
    "rowFrameImu": 6,
    "imuSliderLen": 125,
    "schedulerHeight": 310,
    "rowFrameImage": 3,
    "imgWidth": 200,
    "imgRowSpan": 2  # Will be dynamically calculated based on image aspect ratio
}

RegularMacSet = {
    "sliderW": 338,
    "sixW": 5,
    "rowUnbindButton": 5,
    "rowJoint1": 11,
    "sliderLen": 150,
    "rSpan": 3,
    "rowJoint2": 2,
    "rowFrameImu": 6,
    "imuSliderLen": 125,
    "schedulerHeight": 310,
    "rowFrameImage": 3,
    "imgWidth": 200,
    "imgRowSpan": 2  # Will be dynamically calculated based on image aspect ratio
}

DoF16WinSet = {
    "sliderW": 380,
    "sixW": 6,
    "rowUnbindButton": 7,
    "rowJoint1": 12,
    "sliderLen": 220,
    "rSpan": 3,
    "rowJoint2": 2,
    "rowFrameImu": 8,
    "imuSliderLen": 260,
    "schedulerHeight": 310,
    "rowFrameImage": 3,
    "imgWidth": 350,         # Increased to 1.5x (300 * 1.5 = 450) for even better visibility
    "imgRowSpan": 4          # Increased row span to accommodate larger image
}

DoF16MacSet = {
    "sliderW": 338,
    "sixW": 5,
    "rowUnbindButton": 7,
    "rowJoint1": 13,
    "sliderLen": 160,
    "rSpan": 3,
    "rowJoint2": 2,
    "rowFrameImu": 8,
    "imuSliderLen": 200,
    "schedulerHeight": 310,
    "rowFrameImage": 3,
    "imgWidth": 320,         # Increased to 1.5x (280 * 1.5 = 420) for even better visibility on Mac
    "imgRowSpan": 4          # Increased row span to accommodate larger image
}

CheroWinSet = {
    "sliderW": 320,
    "sixW": 6,
    "rowUnbindButton": 5,
    "rowJoint1": 11,
    "sliderLen": 150,
    "rSpan": 3,
    "rowJoint2": 2,
    "rowFrameImu": 6,
    "imuSliderLen": 125,
    "schedulerHeight": 310,
    "rowFrameImage": 3,
    "imgWidth": 200,
    "imgRowSpan": 2
}

CheroMacSet = {
    "sliderW": 338,
    "sixW": 5,
    "rowUnbindButton": 5,
    "rowJoint1": 11,
    "sliderLen": 150,
    "rSpan": 3,
    "rowJoint2": 2,
    "rowFrameImu": 6,
    "imuSliderLen": 125,
    "schedulerHeight": 310,
    "rowFrameImage": 3,
    "imgWidth": 200,
    "imgRowSpan": 2
}

parameterWinSet = {
    "Nybble": RegularWinSet,
    "Bittle": RegularWinSet,
    # "BittleX": RegularWinSet,
    "BittleX+Arm": BittleRWinSet,
    "DoF16": DoF16WinSet,
    "Chero": CheroWinSet,
    "Quaddle": CheroWinSet,
}

parameterMacSet = {
    "Nybble": RegularMacSet,
    "Bittle": RegularMacSet,
    # "BittleX": RegularMacSet,
    "BittleX+Arm": BittleRMacSet,
    "DoF16": DoF16MacSet,
    "Chero": CheroMacSet,
    "Quaddle": CheroMacSet,
}

# word_file = '/usr/share/dict/words'
# WORDS = open(word_file).read().splitlines()
animalNames = [  # used for memorizing individual frames
    'ant', 'bat', 'bear', 'bee', 'bird', 'buffalo', 'cat', 'chicken', 'cow', 'dog', 'dolphin', 'duck', 'elephant',
    'fish', 'fox', 'frog', 'goose', 'goat', 'horse', 'kangaroo', 'lion', 'monkey', 'owl', 'ox', 'penguin', 'person',
    'pig', 'rabbit', 'sheep', 'tiger', 'whale', 'wolf', 'zebra']
WORDS = animalNames


class SkillComposer:
    def __init__(self,model, lan):
        global language
        language = lan
        assert_dtr_rts = assertSerialControlLines(normalizeBoardVersion(model, None))
        smartConnectPorts(assert_dtr_rts=assert_dtr_rts, prompt_replug=False)
        if not config.model_:
            config.model_ = model
            print('Use the model set in the UI interface.')
        self.configName = normalizeModelName(config.model_)
        config.model_ = config.model_.replace(' ','')
        if config.model_== 'BittleX':
            self.model = 'Bittle'
        elif config.model_== 'NybbleQ':
            self.model = 'Nybble'
        else:
            self.model = normalizeModelName(config.model_)
        self.is6dof = self.model in ('Chero','Quaddle')
        try:
            with open(defaultConfPath, "r", encoding="utf-8") as f:
                lines = f.readlines()
                # f.close()
            lines = [line.split('\n')[0] for line in lines]  # remove the '\n' at the end of each line
            num = len(lines)
            logger.debug(f"len(lines): {num}")
            self.defaultLan = lines[0]
            self.defaultPath = lines[2]
            self.defaultSwVer = lines[3]
            self.defaultBdVer = lines[4]
            self.defaultMode = lines[5]
            if len(lines) >= 8:
                self.defaultCreator = lines[6]
                self.defaultLocation = lines[7]
            else:
                self.defaultCreator = txt('Nature')
                self.defaultLocation = txt('Earth')

            self.configuration = [self.defaultLan, self.configName, self.defaultPath, self.defaultSwVer, self.defaultBdVer,
                                  self.defaultMode, self.defaultCreator, self.defaultLocation]

        except Exception as e:
            print('Create configuration file')
            self.defaultLan = 'English'
            self.defaultPath = releasePath[:-1]
            self.defaultSwVer = '2.0'
            self.defaultBdVer = NyBoard_version
            self.defaultMode = 'Standard'
            self.defaultCreator = txt('Nature')
            self.defaultLocation = txt('Earth')
            self.configuration = [self.defaultLan, self.configName, self.defaultPath, self.defaultSwVer, self.defaultBdVer,
                                  self.defaultMode, self.defaultCreator, self.defaultLocation]

        self.postureTable = postureDict[self.model]
        self.scaleNames = scaleNames[self.model]

        self.window = Tk()
        self.sliders = list()
        self.values = list()
        self.dialValue = list()
        self.controllerLabels = list()
        self.binderValue = list()
        self.binderButton = list()
        self.previousBinderValue = [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
        # On macOS, keep listening even when no robot responds during startup.
        self.keepChecking = bool(goodPorts) or platform.system() == "Darwin"
        self.boardVer = config.version_
        self.ws_client = None
        self.wifiIpVar = StringVar(value="192.168.")
        self.wifiConnectButton = None
        self._prev_good_port_count = 0
        self.ready = 0
        self.creatorInfoAcquired = False
        self.creator = StringVar()
        self.location = StringVar()
        self.creator.set(txt('Nature'))
        self.location.set(txt('Earth'))

        self.OSname = self.window.call('tk', 'windowingsystem')
        print(self.OSname)
        self.window.geometry('+100+10')
        self.window.resizable(False, False)
        
        if self.OSname == 'aqua':
            self.backgroundColor = 'gray'
        else:
            self.backgroundColor = None

        if self.OSname == 'win32':
            winVer = platform.release()
            printH('Windows version:', winVer)
            self.window.iconbitmap(resourcePath + 'Petoi.ico')
            # global frameItemWidth
            if winVer.isnumeric() and int(winVer) > 10:
                self.frameItemWidth = [2, 4, 3, 5, 4, 4, 6, 3, 3]  # for some Windows 11, 10 -> 6
            else:
                self.frameItemWidth = [2, 4, 3, 5, 4, 4, 10, 3, 3]
            self.headerOffset = [0, 0, 0, 0, 0, 0, 0, 0, 0]

            self.parameterSet = parameterWinSet[self.model]
            # self.buttonW = 20
            self.buttonW = 10
            self.calibButtonW = 8
            self.canvasW = 330
            self.mirrorW = 2
            self.MirrorW = 10
            self.connectW = 8
            self.dialW = 7
            self.portW = 5
            self.dialPad = 2
        else:
            if self.OSname == 'aqua':
                self.frameItemWidth = [2, 2, 3, 4, 3, 3, 4, 1, 1]
                self.headerOffset = [2, 2, 2, 2, 2, 2, 2, 2, 2]
            else:
                self.frameItemWidth = [2, 2, 3, 4, 4, 4, 5, 2, 2]
                self.headerOffset = [0, 0, 1, 1, 0, 0, 0, 0, 1]

            self.parameterSet = parameterMacSet[self.model]

            # self.buttonW = 18
            self.buttonW = 8
            self.calibButtonW = 6
            self.canvasW = 420
            self.mirrorW = 1
            self.MirrorW = 9
            self.connectW = 8
            self.dialW = 6
            self.portW = 12
            self.dialPad = 3

        self.myFont = tkFont.Font(
            family='Times New Roman', size=20, weight='bold')
        self.window.title(txt('skillComposerTitle'))
        self.totalFrame = 0
        self.activeFrame = 0
        self.frameList = list()
        self.frameData = [0, 0, 0, 0,
                          0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
                          8, 0, 0, 0, ]
        self.originalAngle = [0, 0, 0, 0,
                              0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
                              8, 0, 0, 0, ]
        self.pause = False
        self.playStop = False
        self.mirror = False
        self.createMenu()
        self.createController()
        if config.model_== 'NybbleQ':
            self.placeProductImage(config.model_)
        else:
            self.placeProductImage(self.model)
        self.createDial()
        self.createPosture()
        self.createSkillEditor()
        self.createRowScheduler()

        self.window.protocol('WM_DELETE_WINDOW', self.on_closing)
        self.window.update()

        self.window.focus_force()    # force the main interface to get focus
        self.ready = 1
        if self.keepChecking:
            self._start_serial_monitor()
        self.window.mainloop()


    def createMenu(self):
        self.menubar = Menu(self.window, background='#ff8000', foreground='black', activebackground='white',
                            activeforeground='black')
        file = Menu(self.menubar, tearoff=0, background='#ffcc99', foreground='black')
        for m in modelOptions:
            file.add_command(label=m, command=lambda model=m: self.changeModel(model))
        self.menubar.add_cascade(label=txt('Model'), menu=file)

        lan = Menu(self.menubar, tearoff=0)
        for l in languageList:
            lan.add_command(label=languageList[l]['lanOption'], command=lambda lanChoice=l: self.changeLan(lanChoice))
        self.menubar.add_cascade(label=txt('lanMenu'), menu=lan)

        util = Menu(self.menubar, tearoff=0)
        util.add_command(label=txt('Eye color picker'), command=lambda: self.popEyeColor())
        util.add_command(label=txt('Creator Information'), command=lambda: self.getCreatorInfo(True))
        self.menubar.add_cascade(label=txt('Utility'), menu=util)
        
        helpMenu = Menu(self.menubar, tearoff=0)
        helpMenu.add_command(label=txt('About'), command=self.showAbout)
        self.menubar.add_cascade(label=txt('Help'), menu=helpMenu)

        self.window.config(menu=self.menubar)

    def scheduler(self):
        print('Scheduler')

    def uploadFirmware(self):
        print('Uploader')
        Uploader()

    def createController(self):
        self.frameController = Frame(self.window)
        self.frameController.grid(row=0, column=0, rowspan=9, padx=(5, 10), pady=5)
        label = Label(self.frameController, text=txt('Joint Controller'), font=self.myFont)
        # Adjust columnspan for Chero's 5-column layout
        if self.is6dof:
            label.grid(row=0, column=0, columnspan=5)
        else:
            label.grid(row=0, column=0, columnspan=8)
        self.controllerLabels.append(label)
        unbindButton = Button(self.frameController, text=txt('Unbind All'), fg='blue', command=self.unbindAll)
        rowUnbindButton = self.parameterSet['rowUnbindButton']    # The row number where the unbind button is located
        # Adjust Unbind All button position for Chero's 5-column layout
        if self.is6dof:
            unbindButton.grid(row=rowUnbindButton, column=2, columnspan=1)  # Center it in column 2
        else:
            unbindButton.grid(row=rowUnbindButton, column=3, columnspan=2)
        self.controllerLabels.append(unbindButton)
        
        centerWidth = 2
        
        # For Chero, show 6 joints (0, 1, 2, 3, 4, 5) - independent system
        if self.is6dof:
            numJoints = 6
        else:
            numJoints = 16
            
        for i in range(numJoints):
            cSPAN = 1
            if self.is6dof:
                # Chero layout: joints 0,1 horizontal, joints 2,3,4,5 vertical (like DoF16 joints 8,9,10,11)
                if i < 2:  # Joints 0, 1 - horizontal
                    tickDirection = 1
                    cSPAN = 2  # Each horizontal slider spans 2 columns
                    ROW = 0
                    if i == 0:
                        COL = 0  # Joint 0: columns 0-1
                    else:
                        COL = 3  # Joint 1: columns 3-4
                    rSPAN = 1
                    ORI = HORIZONTAL
                    LEN = self.parameterSet['sliderW'] // 2  # Make slider length shorter too
                else:  # Joints 2, 3, 4, 5 - vertical (like DoF16 joints 8,9,10,11)
                    tickDirection = -1
                    # Map Chero joints 2,3,4,5 to DoF16 layout positions 8,9,10,11
                    if i == 2:  # Joint 2 -> position like DoF16 joint 8 (left front)
                        leftQ = True
                        frontQ = True
                    elif i == 3:  # Joint 3 -> position like DoF16 joint 9 (right front)
                        leftQ = False
                        frontQ = True
                    elif i == 4:  # Joint 4 -> position like DoF16 joint 10 (right back)
                        leftQ = False
                        frontQ = False
                    else:  # Joint 5 -> position like DoF16 joint 11 (left back)
                        leftQ = True
                        frontQ = False
                    
                    LEN = self.parameterSet['sliderLen']
                    rSPAN = self.parameterSet['rSpan']
                    ROW = self.parameterSet['rowJoint2'] + (1 - frontQ) * (rSPAN + 2)
                    
                    # Use specific columns: joints 2,5 at column 0; joints 3,4 at column 4
                    if leftQ:
                        COL = 0  # Joints 2,5: column 0
                    else:
                        COL = 4  # Joints 3,4: column 4
                    ORI = VERTICAL
            else:
                # Original logic for other models
                if i < 4:
                    tickDirection = 1
                    cSPAN = 4
                    if i < 2:
                        ROW = 0
                    else:
                        ROW = self.parameterSet['rowJoint1']    # The row number of the label with joint number 2 and 3

                    if 0 < i < 3:
                        COL = 4
                    else:
                        COL = 0
                    rSPAN = 1
                    ORI = HORIZONTAL
                    LEN = self.parameterSet['sliderW']
                else:
                    tickDirection = -1
                    leftQ = (i - 1) % 4 > 1
                    frontQ = i % 4 < 2
                    # upperQ = i / 4 < 3

                    LEN = self.parameterSet['sliderLen']    # The length of the slider rail corresponding to joint numbers 4 to 15
                    rSPAN = self.parameterSet['rSpan']    # The number of rows occupied by the slider rail corresponding to joint numbers 4 to 15
                    ROW = self.parameterSet['rowJoint2'] + (1 - frontQ) * (rSPAN + 2)    # The row number of the label with joint number 4 or 15 is located

                    if leftQ:
                        COL = 3 - i // 4
                    else:
                        COL = centerWidth + 2 + i // 4
                    ORI = VERTICAL

            stt = NORMAL
            if i in NaJoints[self.model]:
                clr = 'light yellow'
                stt = DISABLED
            else:
                clr = 'yellow'
            if self.is6dof:
                # For Chero, Quaddle joints 2,3,4,5 should have side labels corresponding to DoF16 joints 8,9,10,11
                if i in range(2, 6):  # Joints 2,3,4,5
                    # Map Chero and Quaddle joints 2,3,4,5 to DoF16 joints 8,9,10,11 labels
                    dof16_index = i + 6  # 2->8, 3->9, 4->10, 5->11
                    sideLabel = txt(sideNames[dof16_index % 8]) + '\n'
                else:
                    sideLabel = ''
            else:
                if i in range(8, 12):
                    sideLabel = txt(sideNames[i % 8]) + '\n'
                else:
                    sideLabel = ''
            label = Label(self.frameController,
                          text=sideLabel + '(' + str(i) + ')\n' + txt(self.scaleNames[i]))

            value = DoubleVar()
            # Special range for Chero-like joints
            if self.is6dof:
                if i == 0:  # Head pan joint
                    from_val = -45
                    to_val = 250
                elif i == 1:  # Head tilt joint
                    from_val = -5
                    to_val = 125
                elif i in [2, 3, 4, 5] and self.model == 'Quaddle':
                    quaddle_leg_ranges = {2: (-230, 70), 3: (-230, 70), 4: (-50, 250), 5: (-50, 250)}
                    from_val, to_val = quaddle_leg_ranges[i]
                elif i in [2, 3, 4, 5] and self.model == 'Chero':
                    chero_leg_ranges = {2: (-85, 70), 3: (-85, 70), 4: (-80, 85), 5: (-80, 85)}
                    from_val, to_val = chero_leg_ranges[i]
                elif i in [2, 3]:  # Shoulder joints (fallback)
                    from_val = -85
                    to_val = 70
                elif i in [4, 5]:  # Arm joints (fallback)
                    from_val = -80
                    to_val = 85
                else:
                    from_val = -180 * tickDirection
                    to_val = 180 * tickDirection
            else:
                from_val = -180 * tickDirection
                to_val = 180 * tickDirection
            
            sliderBar = Scale(self.frameController, state=stt, fg='blue', bg=clr, variable=value, orient=ORI,
                              borderwidth=2, relief='flat', width=8, from_=from_val, to=to_val,
                              length=LEN, tickinterval=90, resolution=1, repeatdelay=100, repeatinterval=100,
                              command=lambda value, idx=i: self.setAngle(idx, value))
            sliderBar.set(0)
            if self.is6dof and i >= 2:
                # For Chero vertical sliders, use smaller columnspan to prevent overlap
                label.grid(row=ROW + 1, column=COL, columnspan=1, pady=2, sticky='s')
            else:
                label.grid(row=ROW + 1, column=COL, columnspan=cSPAN, pady=2, sticky='s')
            sliderBar.grid(row=ROW + 2, column=COL, rowspan=rSPAN, columnspan=cSPAN)

            self.sliders.append(sliderBar)
            self.values.append(value)
            self.controllerLabels.append(label)

            # Create binder buttons for all joints (including Chero)
            if i in range(numJoints):
                binderValue = IntVar()
                values = {"+": 1,
                          "-": -1, }
                for d in range(2):
                    button = Radiobutton(self.frameController, text=list(values)[d], fg='blue', variable=binderValue,
                                         value=list(values.values())[d], indicator=0, state=stt,
                                         background="light blue", width=1,
                                         command=lambda joint=i: self.updateRadio(joint))
                    if self.is6dof:
                        # For Chero, all joints are vertical sliders (except 0,1 which are horizontal)
                        if i < 2:  # Joints 0,1 are horizontal - buttons should be in label row at specific positions
                            if d == 0:  # + button
                                if i == 0:
                                    button.grid(row=ROW + 1, column=1, sticky='e')  # + button at right edge of column 1
                                else:  # i == 1
                                    button.grid(row=ROW + 1, column=4, sticky='e')  # + button at right edge of column 4
                            else:  # - button
                                if i == 0:
                                    button.grid(row=ROW + 1, column=0, sticky='w')  # - button at left edge of column 0
                                else:  # i == 1
                                    button.grid(row=ROW + 1, column=3, sticky='w')  # - button at left edge of column 3
                        else:  # Joints 2,3,4,5 are vertical
                            button.grid(row=ROW + 2 + d * (rSPAN - 1), column=COL, sticky='ns'[d])
                    else:
                        # Original logic for other models
                        if i < 4:
                            button.grid(row=ROW + 1, column=COL + (1 - d) * (cSPAN - 1), sticky='s')
                        else:
                            button.grid(row=ROW + 2 + d * (rSPAN - 1), column=COL, sticky='ns'[d])
                    binderValue.set(0)
                    if d == 0:
                        tip(button, txt('tipBinder'))
                    else:
                        tip(button, txt('tipRevBinder'))
                    self.binderButton.append(button)
                self.binderValue.append(binderValue)

        self.frameImu = Frame(self.frameController)
        rowFrameImu = self.parameterSet['rowFrameImu']    # The row number of the IMU button frame is located
        sliderLen = self.parameterSet['imuSliderLen']     # The length of the IMU slider rail
        # Adjust IMU frame layout based on model
        if self.is6dof:
            # For Chero, use columns 1-3 in 5-column layout
            self.frameImu.grid(row=rowFrameImu, column=1, rowspan=6, columnspan=3)
        else:
            # For other models, keep original layout
            self.frameImu.grid(row=rowFrameImu, column=3, rowspan=6, columnspan=2)
        for i in range(6):
            frm = -40
            to2 = 40
            if i in axisDisable[self.model]:
                stt = DISABLED
                clr = 'light yellow'
            else:
                stt = NORMAL
                clr = 'yellow'
            if i == 2:
                frm = -30
                to2 = 30
            elif i == 3:
                frm = -15
                to2 = 15
            elif i == 4:
                frm = -50
                to2 = 40

            label = Label(self.frameImu, text=txt(sixAxisNames[i]), width=self.parameterSet['sixW'], height=2, fg='blue',
                          bg='Light Blue')

            value = DoubleVar()
            sliderBar = Scale(self.frameImu, state=stt, fg='blue', bg=clr, variable=value, orient=HORIZONTAL,
                              borderwidth=2, relief='flat', width=10, from_=frm, to=to2, length=sliderLen, resolution=1,
                              command=lambda ang, idx=i: self.set6Axis(idx, ang))  # tickinterval=(to2-frm)//4,
            sliderBar.set(0)
            label.grid(row=i, column=0)
            sliderBar.grid(row=i, column=1, columnspan=centerWidth)
            self.sliders.append(sliderBar)
            self.values.append(value)
            self.controllerLabels.append(label)

    def buttDialAct(self,idx, bAct = False):
        if bAct:
            self.dialValue[idx].set(True)
            self.frameDial.winfo_children()[idx+1].config(fg='green')
        else:
            self.dialValue[idx].set(False)
            self.frameDial.winfo_children()[idx+1].config(fg='red')

    def deacGyro(self):
        self.boardVer = config.version_
        # printH("boardVer:", self.boardVer)
        if not self.boardVer:
            logger.warning(f"boardVer is empty, skipping gyro deactivation. config.version_: '{config.version_}'")
            return
        if self.boardVer[0] == 'N':
            res = self.composeSend(goodPorts, ['G', 0])
            if res != -1:
                if res[0][0] == 'G':
                    res = self.composeSend(goodPorts, ['G', 0])
                    if res != -1 and res[0][0] == 'g':
                        self.buttDialAct(2, False)
                        # printH("gyro status:", res)
                        logger.debug(f'gyro is deactived successfully.')
                    else:
                        self.buttDialAct(2, True)
                elif res[0][0] == 'g':
                    self.buttDialAct(2, False)
                    # printH("gyro status:", res)
                    logger.debug(f'gyro status:{res}')
                else:
                    self.buttDialAct(2, True)
            else:
                self.buttDialAct(2, True)
        else:
            res = self.composeSend(goodPorts, ['gb', 0])
            # printH("res:", res)
            if res != -1 and res[0][0] == 'g':
                self.buttDialAct(2, False)
                # print("Gyro is deactived successfully.")
                logger.debug(f'gyro is deactived successfully.')
            else:
                self.buttDialAct(2, True)
        # printH("gyro status:", self.dialValue[2].get())
        logger.debug(f'gyro status:{self.dialValue[2].get()}')


    def createDial(self):
        self.frameDial = Frame(self.window)
        self.frameDial.grid(row=0, column=1)
        labelDial = Label(self.frameDial, text=txt('State Dials'), font=self.myFont)
        labelDial.grid(row=0, column=0, columnspan=5, pady=5)
        defaultValue = [1, 1, 0, 0]
        textColor = ['red','green']
        for i in range(len(dialTable)):
            key = list(dialTable)[i]
            if len(goodPorts) > 0 or i == 0:
                dialState = NORMAL
            else:
                dialState = DISABLED
            # if i == 2:#disable gyro
            #    dialState = DISABLED
            if i == 0:
                wth = self.connectW
                if len(goodPorts) > 0 and self.keepChecking:
                    defaultValue[0] = True
                    key = 'Connected'
                else:
                    defaultValue[0] = False
                    key = 'Connect'
            else:
                wth = self.dialW
            value = BooleanVar()
            button = Checkbutton(self.frameDial, text=txt(key), indicator=0, width=wth, fg=textColor[defaultValue[i]], state=dialState,
                                 var=value, command=lambda idx=i: self.dial(idx))
            value.set(defaultValue[i])
            self.dialValue.append(value)
            button.grid(row=1, column=i + (i > 0), padx=self.dialPad)
            tip(button, txt(tipDial[i]))
        # for i in range(len(dialTable)):
        #     printH(list(dialTable)[i], self.dialValue[i].get())
        self.createPortMenu()
        
        wifiEntry = Entry(self.frameDial, textvariable=self.wifiIpVar, width=18)
        wifiEntry.grid(row=2, column=0, columnspan=4, padx=3, sticky=E + W)
        self.wifiConnectButton = Button(
            self.frameDial,
            text=txt("wifiWsConnect"),
            fg="blue",
            width=self.dialW - 2,
            command=self.onWifiConnectClick,
        )
        self.wifiConnectButton.grid(row=2, column=4, padx=3)
        tip(wifiEntry, "ws://IP:81 OpenCat ESP32")

        self.newCmd = StringVar()
        entryCmd = Entry(self.frameDial, textvariable=self.newCmd)
        entryCmd.grid(row=3, column=0, columnspan=4, padx=3, sticky=E + W)
        button = Button(self.frameDial,text=txt('Send'),fg='blue',width=self.dialW-2,command=self.sendCmd)
        button.grid(row=3, column=4, padx=3)
        entryCmd.bind('<Return>',self.sendCmd)


    def createPortMenu(self):
        self.port = StringVar()
        self.options = [txt('None')]  # goodPorts.values())
        self.portMenu = OptionMenu(self.frameDial, self.port, *self.options)

        self.portMenu.config(width=self.portW, fg='blue')
        self.port.trace('w', lambda *args: self.changePort(''))
        self.portMenu.grid(row=1, column=1, padx=2)
        self.updatePortMenu()

        tip(self.portMenu, txt('tipPortMenu'))

    def updatePortMenu(self):
        logger.debug("Updating port menu")
        self.options = list(goodPorts.values())
        menu = self.portMenu['menu']
        menu.delete(0, 'end')
        dialBtnStt = NORMAL
        portMenuStt = NORMAL
        #        self.dialValue[0].set(self.keepChecking)
        if len(self.options) == 0:
            self.options.insert(0, txt('None'))
            dialBtnStt = DISABLED
            if self._ws_ready():
                dialBtnStt = NORMAL
            portMenuStt = DISABLED
            if self.keepChecking:
                self.dialValue[0].set(True)
                self.frameDial.winfo_children()[1].config(text=txt('Listening'), fg='orange')
            else:
                self.frameDial.winfo_children()[1].config(text=txt('Connect'), fg='red')
        else:
            #            global currentModel
            #            if currentModel != model:
            #                self.changeModel(currentModel)# doesn't work yet
            if len(self.options) > 1:
                self.options.insert(0, txt('All'))
            if self.keepChecking:
                self.frameDial.winfo_children()[1].config(text=txt('Connected'), fg='green')
                self.deacGyro()
        for string in self.options:
            menu.add_command(label=string, command=lambda p=string: self.port.set(p))
        self.port.set(self.options[0])

        buttons = [self.frameDial.winfo_children()[i] for i in [2,3,4]]# [2,4] by skipping 3 was used to disable the gyro
        for b in buttons:
            b.config(state=dialBtnStt)
        self.portMenu.config(state=portMenuStt)
        self._sync_wifi_button_from_connection()
        prev_n = self._prev_good_port_count
        self._prev_good_port_count = len(goodPorts)
        if len(goodPorts) > 0 and prev_n == 0:
            self.window.after(600, self._try_auto_wifi_from_serial_thread)
            # probe with '?' finishes shortly after ports appear — align UI to board model
            self.window.after(1500, self.sync_ui_from_hardware_model_after_connect)
        logger.debug("Finished updating port menu")

    def sync_ui_from_hardware_model_after_connect(self):
        """Rebuild controller when runtime config.model_ (serial/WiFi ?) differs from the Model menu (self.configName)."""
        if not getattr(self, "ready", 0):
            return
        raw = getattr(config, "model_", "") or ""
        desired = self._desired_menu_label_for_runtime_config(raw)
        if not desired:
            logger.debug(f"sync_ui: no menu mapping for config.model_={raw!r}")
            return
        cur = self.configName or ""
        if desired.replace(" ", "") != cur.replace(" ", ""):
            logger.info(f"SkillComposer sync model UI: {cur!r} -> {desired!r} (runtime config.model_={raw!r})")
            try:
                self.changeModel(desired)
            except Exception as e:
                logger.debug(f"sync_ui changeModel failed: {e}")
        else:
            config.model_ = self.configName.replace(" ", "")
            try:
                updatePostureTable()
            except Exception:
                pass

    def _desired_menu_label_for_runtime_config(self, raw):
        """Map config.model_(banner/shorthand) to a label in modelOptions."""
        if not raw:
            return None
        m = self._menu_label_from_board_line_for_wifi(raw)
        if m:
            return m
        c = raw.replace(" ", "").upper()
        for opt in modelOptions:
            if c == opt.replace(" ", "").upper():
                return opt
        return None

    def changePort(self, magicArg):
        global ports
        buttons = [self.frameDial.winfo_children()[i] for i in [2,3,4]]# [2,4] by skipping 3 was used to disable the gyro
        for b in buttons:
            if len(goodPorts) == 0 and not self._ws_ready():
                b.config(state=DISABLED)
            else:
                b.config(state=NORMAL)

        inv_dict = {v: k for k, v in goodPorts.items()}
        if self.port.get() == txt('All'):
            ports = goodPorts
        elif self.port.get() == txt('None'):
            ports = []
        else:
            singlePort = inv_dict[self.port.get()]
            ports = [singlePort]

    def _valid_ipv4(self, s):
        s = (s or "").strip()
        parts = s.split(".")
        if len(parts) != 4:
            return False
        try:
            for p in parts:
                n = int(p)
                if n < 0 or n > 255:
                    return False
            return True
        except ValueError:
            return False

    def _ws_ready(self):
        return self.ws_client is not None and self.ws_client.is_connected

    def _set_wifi_button_state(self, connected):
        if not self.wifiConnectButton:
            return
        if connected:
            self.wifiConnectButton.config(text=txt("wifiWsConnected"), fg="green")
        else:
            self.wifiConnectButton.config(text=txt("wifiWsConnect"), fg="blue")

    def _sync_wifi_button_from_connection(self):
        """Keep WiFi OK button aligned with actual WebSocket state."""
        self._set_wifi_button_state(self._ws_ready())

    def composeSend(self, port, task, timeout=0):
        queue = splitTaskForLargeAngles(task)
        last = -1
        for sub in queue:
            if port and len(port) > 0:
                last = send(port, sub, timeout)
            elif self._ws_ready():
                last = self._send_task_ws(sub, timeout)
            else:
                last = -1
        return last

    def _send_task_ws(self, task, timeout=0):
        payload = build_task_wire_bytes(task)
        if not payload:
            return -1
        cmd = _wire_payload_to_ws_command(payload)
        if not cmd:
            return -1
        body = self.ws_client.send_command(cmd)
        delay = 0
        if len(task) >= 2:
            try:
                delay = float(task[-1])
            except (TypeError, ValueError):
                delay = 0
        if delay > 0:
            time.sleep(delay)
        if body is False:
            self._disconnect_websocket()
            return -1
        line = "k"
        if body:
            parts = body.replace("\r", "\n").split("\n")
            for ln in reversed(parts):
                lt = ln.strip()
                if lt:
                    line = lt.split()[0] if lt.split() else lt
                    break
        return [[line + "\n"], ""]

    def _disconnect_websocket(self):
        if self.ws_client:
            self.ws_client.disconnect()
            self.ws_client = None
        self._set_wifi_button_state(False)
        try:
            self.updatePortMenu()
        except Exception:
            pass

    def _connect_websocket(self, ip, show_err=True):
        if websocket is None:
            if show_err:
                messagebox.showerror("", txt("wifiWsNeedModule"), parent=self.window)
            return False
        ip = (ip or "").strip()
        if not self._valid_ipv4(ip):
            if show_err:
                messagebox.showwarning("", txt("wifiIpInvalid"), parent=self.window)
            return False
        self._disconnect_websocket()
        self.ws_client = SkillComposerWSClient(ip, 81)
        if self.ws_client.connect():
            self._set_wifi_button_state(True)
            self.updatePortMenu()
            self._wifi_schedule_model_query_after_connect()
            # If '?' is slow or empty on first try, re-check config after board info may arrive
            self.window.after(2800, self.sync_ui_from_hardware_model_after_connect)
            return True
        self.ws_client = None
        if show_err:
            messagebox.showerror("", txt("wifiWsFailed"), parent=self.window)
        return False

    def _menu_label_from_board_line_for_wifi(self, board_line):
        """Map firmware text line from '?' reply to Model menu entry (same options as Serial discovery)."""
        if not board_line:
            return None
        line = board_line.strip()
        if 'Nybble' in line:
            if 'Q' in line.replace(' ', '').upper():
                return 'Nybble Q'
            return 'Nybble'
        if 'DoF16' in line:
            return 'DoF16'
        if 'Chero' in line:
            return 'Chero'
        if 'Mini' in line or 'Quaddle' in line:
            return 'Quaddle'
        if 'Bittle' in line:
            compact = line.replace(' ', '')
            if 'X+Arm' in compact or 'X+ARM' in compact.upper():
                return 'Bittle X+Arm'
            if 'X' in line:
                return 'Bittle X'
            return 'Bittle'
        return None

    def _apply_wifi_board_info_text(self, body):
        """Parse WiFi '?' reply like serial; sync UI only when a model name is recognized."""
        if body is False or body is None:
            text = ""
        else:
            text = str(body).strip()
        model_ok = False
        if text:
            model_ok = getModelAndVersion(['?', text])
        if model_ok:
            self.sync_ui_from_hardware_model_after_connect()
        else:
            logger.debug("WiFi ? reply has no recognized model; keeping current UI selection")
        self._disable_random_and_gyro_after_connect()

    def _disable_random_and_gyro_after_connect(self):
        """After WiFi identify Chero/Quaddle, send z0 and gb to stop random motion and gyro."""
        model = getattr(config, 'model_', None) or getattr(self, 'model', '') or getattr(self, 'configName', '')
        if not isCheroLikeModel(model):
            return
        try:
            self.composeSend(ports, ['z0', 0])
            self.composeSend(ports, ['gb', 0])
            if len(self.dialValue) > 3:
                self.buttDialAct(3, False)
                self.buttDialAct(2, False)
            logger.info("Chero/Quaddle WiFi: sent z0 and gb (random off, gyro off)")
        except Exception as e:
            logger.debug(f"disable random/gyro after WiFi connect failed: {e}")

    def _wifi_fetch_banner_over_ws(self, client):
        """Issue '?' like UART wire; try several command strings the bridge may expect."""
        cmds = ["?\n", "?"]
        try:
            wire_cmd = _wire_payload_to_ws_command(build_task_wire_bytes(["?", 0]))
            if isinstance(wire_cmd, str) and wire_cmd not in cmds:
                cmds.append(wire_cmd)
        except Exception:
            pass
        for c in cmds:
            try:
                body = client.send_command(c)
            except Exception as e:
                logger.debug(f"WiFi banner cmd {c!r}: {e}")
                body = ""
            if body is False:
                continue
            text = str(body).strip()
            if text:
                return text
        return ""

    def _wifi_schedule_model_query_after_connect(self):
        """After WS connect, send '?' like serial testPort (ardSerial.getModelAndVersion)."""
        client = self.ws_client
        if not client or not client.is_connected:
            return

        def work():
            try:
                body = self._wifi_fetch_banner_over_ws(client)
            except Exception as e:
                logger.debug(f"WiFi banner query failed: {e}")
                body = ""

            def apply():
                if self.ws_client is not client:
                    return
                if not client.is_connected:
                    self._disconnect_websocket()
                    return
                self._apply_wifi_board_info_text(body)
                if not client.is_connected:
                    self._disconnect_websocket()

            try:
                self.window.after(0, apply)
            except Exception:
                pass

        threading.Thread(target=work, daemon=True).start()

    def onWifiConnectClick(self):
        if self._ws_ready():
            self._disconnect_websocket()
            return
        ip = self.wifiIpVar.get().strip()
        if self._valid_ipv4(ip):
            self._connect_websocket(ip, show_err=True)
            return
        # Prefer global `ports` (same as composeSend); fallback to goodPorts e.g. port menu "None".
        if self._serial_main_engines():

            def work():
                ip2 = self._query_ip_on_serial(probe=b"w?\n")
                if not ip2:
                    ip2 = self._query_ip_on_serial(probe=b"w\n")

                def apply():
                    if ip2:
                        self.wifiIpVar.set(ip2)
                        self._connect_websocket(ip2, show_err=True)
                    else:
                        messagebox.showwarning("", txt("wifiIpInvalid"), parent=self.window)

                self.window.after(0, apply)

            threading.Thread(target=work, daemon=True).start()
            return
        messagebox.showwarning("", txt("wifiIpInvalid"), parent=self.window)

    def _serial_main_engines(self):
        """SerialEngine list: same objects used for Send (global ports), then goodPorts if needed."""
        global ports
        engines = []
        if isinstance(ports, list) and len(ports) > 0:
            for o in ports:
                e = getattr(o, "main_engine", None)
                if e and getattr(e, "is_open", False):
                    engines.append(e)
        elif isinstance(ports, dict) and len(ports) > 0:
            for o in ports.keys():
                e = getattr(o, "main_engine", None)
                if e and getattr(e, "is_open", False):
                    engines.append(e)
        if not engines:
            for o in goodPorts.keys():
                e = getattr(o, "main_engine", None)
                if e and getattr(e, "is_open", False):
                    engines.append(e)
        return engines

    def _query_ip_on_serial(self, probe=b"w\n"):
        if isinstance(probe, str):
            probe = probe.encode("utf-8")
        if not probe.endswith(b"\n"):
            probe = probe + b"\n"
        for eng in self._serial_main_engines():
            try:
                eng.reset_input_buffer()
                eng.write(probe)
                time.sleep(0.5)
                data = eng.read_all().decode("utf-8", errors="replace")
                for line in data.splitlines():
                    if "IP Address:" in line:
                        tail = line.split("IP Address:", 1)[1].strip()
                        if "WiFi" in tail and "\u672a" in tail:
                            continue
                        ip = _sanitize_ipv4_address(tail)
                        if ip:
                            return ip
                any_ip = _sanitize_ipv4_address(data)
                if any_ip:
                    return any_ip
            except Exception as e:
                logger.debug(f"WiFi IP query: {e}")
        return ""

    def _try_auto_wifi_from_serial_thread(self):
        if not self._serial_main_engines():
            return
        if self._ws_ready():
            return

        def work():
            ip = self._query_ip_on_serial()
            if ip:
                def apply():
                    self.wifiIpVar.set(ip)
                    self._connect_websocket(ip, show_err=False)
                self.window.after(0, apply)

        threading.Thread(target=work, daemon=True).start()

    def createPosture(self):
        self.framePosture = Frame(self.window)
        self.framePosture.grid(row=1, column=1)
        labelPosture = Label(self.framePosture, text=txt('Postures'), font=self.myFont)
        labelPosture.grid(row=0, column=0, columnspan=4)
        i = 0
        for pose in self.postureTable:
            button = Button(self.framePosture, text=txt(pose), fg='blue', width=self.buttonW,
                            command=lambda p=pose: self.setPose(p))
            button.grid(row=i // 3 + 1, column=i % 3, padx=3)
            i += 1

    def createSkillEditor(self):
        self.frameSkillEditor = Frame(self.window)
        self.frameSkillEditor.grid(row=2, column=1)

        labelSkillEditor = Label(self.frameSkillEditor, text=txt('Skill Editor'), font=self.myFont)
        labelSkillEditor.grid(row=0, column=0, columnspan=4)
        pd = 3
        self.buttonPlay = Button(self.frameSkillEditor, text=txt('Play'), width=self.buttonW, fg='green',
                                 command=self.playThread)
        self.buttonPlay.grid(row=1, column=0, padx=pd)

        tip(self.buttonPlay, txt('tipPlay'))

        buttonImp = Button(self.frameSkillEditor, text=txt('Import'), width=self.buttonW, fg='blue',
                           command=self.popImport)
        buttonImp.grid(row=1, column=1, padx=pd)

        tip(buttonImp, txt('tipImport'))
        
        buttonRestart = Button(self.frameSkillEditor, text=txt('Restart'), width=self.buttonW, fg='red',
                               command=self.restartSkillEditor)
        buttonRestart.grid(row=1, column=2, padx=pd)

        tip(buttonRestart, txt('tipRestart'))

        buttonExp = Button(self.frameSkillEditor, text=txt('Export'), width=self.buttonW, fg='blue',
                           command=self.export)
        buttonExp.grid(row=1, column=3, padx=pd)

        tip(buttonExp, txt('tipExport'))

        buttonUndo = Button(self.frameSkillEditor, text=txt('Undo'), width=self.buttonW, fg='blue', state=DISABLED,
                            command=self.restartSkillEditor)
        buttonUndo.grid(row=2, column=0, padx=pd)

        buttonRedo = Button(self.frameSkillEditor, text=txt('Redo'), width=self.buttonW, fg='blue', state=DISABLED,
                            command=self.restartSkillEditor)
        buttonRedo.grid(row=2, column=1, padx=pd)

        cbMiroX = Checkbutton(self.frameSkillEditor, text=txt('mirror'), indicator=0, width=self.MirrorW,
                              fg='blue', variable=self.mirror, onvalue=True, offvalue=False,
                              command=self.setMirror)
        cbMiroX.grid(row=2, column=2, sticky='e', padx=pd)

        tip(cbMiroX, txt('tipMirrorXport'))

        buttonMirror = Button(self.frameSkillEditor, text=txt('>|<'), width=self.mirrorW, fg='blue',
                              command=self.generateMirrorFrame)
        buttonMirror.grid(row=2, column=2, sticky='w', padx=pd)

        tip(buttonMirror, txt('tipMirror'))

        self.gaitOrBehavior = StringVar()
        self.GorB = OptionMenu(self.frameSkillEditor, self.gaitOrBehavior, txt('Gait'), txt('Behavior'))
        self.GorB.config(width=6, fg='blue')
        self.gaitOrBehavior.set(txt('Behavior'))
        self.GorB.grid(row=2, column=3, padx=pd)

        tip(self.GorB, txt('tipGorB'))

    def setMirror(self):
        self.mirror = not self.mirror

    def createRowScheduler(self):
        self.frameRowScheduler = Frame(self.window)  # https://blog.teclado.com/tkinter-scrollable-frames/
        self.frameRowScheduler.grid(row=3, column=1, sticky='we')

        self.vRepeat = IntVar()
        self.loopRepeat = Entry(self.frameRowScheduler, width=self.frameItemWidth[cLoop], textvariable=self.vRepeat)
        self.loopRepeat.grid(row=0, column=cLoop)

        tip(self.loopRepeat, txt('tipRepeat'))

        for i in range(1, len(labelSkillEditorHeader)):
            label = Label(self.frameRowScheduler, text=txt(labelSkillEditorHeader[i]),
                          width=self.frameItemWidth[i] + self.headerOffset[i])
            label.grid(row=0, column=i, sticky='w')
            if tipSkillEditor[i]:
                tip(label, txt(tipSkillEditor[i]))

        schedulerHeight = self.parameterSet['schedulerHeight']    # The height of action frame scheduler
        canvas = Canvas(self.frameRowScheduler, width=self.canvasW, height=schedulerHeight, bd=0)
        scrollbar = Scrollbar(self.frameRowScheduler, orient='vertical', cursor='double_arrow', troughcolor='yellow',
                              width=15, command=canvas.yview)
        self.scrollable_frame = Frame(canvas)

        self.scrollable_frame.bind(
            '<Configure>',
            lambda e: canvas.config(
                scrollregion=canvas.bbox('all')
            )
        )
        canvas.create_window((0, 0), window=self.scrollable_frame, anchor='nw')
        canvas.config(yscrollcommand=scrollbar.set)
        canvas.grid(row=1, column=0, columnspan=len(labelSkillEditorHeader))

        scrollbar.grid(row=1, column=len(labelSkillEditorHeader), sticky='ens')
        self.restartSkillEditor()

    def createImage(self, frame, imgFile, imgW):
        img = Image.open(imgFile)
        ratio = img.size[0] / imgW
        img = img.resize((imgW, round(img.size[1] / ratio)))
        image = ImageTk.PhotoImage(img)
        imageFrame = Label(frame, image=image)    # borderwidth=2, relief='raised'
        imageFrame.image = image
        return imageFrame



    def placeProductImage(self, model):
        rowFrameImage = self.parameterSet['rowFrameImage']    # The row number of the image frame is located
        imgWidth = self.parameterSet['imgWidth']              # The width of image
        rowSpan = self.parameterSet['imgRowSpan']             # The number of lines occupied by the image frame

        # Use model-specific image (Quaddle has its own copy)
        imgFile = resourcePath + model + '.jpeg'

        # Create image normally
        self.frameImage = self.createImage(self.frameController, imgFile, imgWidth)
        
        # Place image at the correct position with proper columnspan for different models
        if self.is6dof:
            # For Chero, use columns 1-3 in 5-column layout for a more compact layout
            self.frameImage.grid(row=rowFrameImage, column=1, rowspan=rowSpan, columnspan=3)
        else:
            # For other models (DoF16, etc.), use the original position
            self.frameImage.grid(row=rowFrameImage, column=3, rowspan=rowSpan, columnspan=2)

    def changeLan(self, l):
        global language
        if self.ready and txt('lan') != l:
            global triggerAxis
            inv_triggerAxis = {txt(v): k for k, v in triggerAxis.items()}
            language = languageList[l]
            self.defaultLan = l
            logger.debug(f"{self.defaultLan}")
            # print(self.defaultLan)
            self.window.title(txt('skillComposerTitle'))
            self.menubar.destroy()
            self.createMenu()
            # print(self.controllerLabels)
            self.controllerLabels[0].config(text=txt('Joint Controller'))
            self.controllerLabels[1].config(text=txt('Unbind All'))
            for i in range(6):
                self.controllerLabels[2 + 16 + i].config(text=txt(sixAxisNames[i]))
            
            # For Chero, update the 6 joints
            if self.is6dof:
                for i in range(6):
                    if i in range(2, 6):  # Joints 2,3,4,5 should have side labels
                        # Map Chero joints 2,3,4,5 to DoF16 joints 8,9,10,11 labels
                        dof16_index = i + 6  # 2->8, 3->9, 4->10, 5->11
                        sideLabel = txt(sideNames[dof16_index % 8]) + '\n'
                    else:
                        sideLabel = '\n'
                    self.controllerLabels[2 + i].config(text=sideLabel + '(' + str(i) + ')\n' + txt(self.scaleNames[i]))
            else:
                for i in range(16):
                    if i in range(8, 12):
                        sideLabel = txt(sideNames[i % 8]) + '\n'
                    else:
                        sideLabel = '\n'
                    self.controllerLabels[2 + i].config(text=sideLabel + '(' + str(i) + ')\n' + txt(self.scaleNames[i]))

                for d in range(2):
                    if d == 0:
                        tip(self.binderButton[i * 2], txt('tipBinder'))
                    else:
                        tip(self.binderButton[i * 2 + 1], txt('tipRevBinder'))

            self.frameDial.destroy()
            self.framePosture.destroy()
            self.frameSkillEditor.destroy()
            self.createDial()
            self.createPosture()
            self.createSkillEditor()
            for i in range(len(labelSkillEditorHeader)):
                if i > 0:
                    self.frameRowScheduler.winfo_children()[i].config(text=txt(labelSkillEditorHeader[i]))
                if tipSkillEditor[i]:
                    tip(self.frameRowScheduler.winfo_children()[i], txt(tipSkillEditor[i]))
            for r in range(len(self.frameList)):
                tip(self.getWidget(r, cLoop), txt('tipLoop'))
                tt = '='  # +txt('Set')
                ft = 'sans 12'
                if self.activeFrame == r:
                    ft = 'sans 14 bold'
                    if self.frameList[r][2] != self.frameData:
                        tt = '!'  # + txt('Save')
                        self.getWidget(r, cSet).config(fg='red')
                self.getWidget(r, cSet).config(text=tt, font=ft)

                step = self.getWidget(r, cStep).get()
                self.getWidget(r, cStep).config(values=('1', '2', '4', '8', '12', '16', '32', '48', '64', txt('max')))
                self.getWidget(r, cStep).delete(0, END)
                if step.isnumeric():
                    self.getWidget(r, cStep).insert(0, step)
                else:
                    self.getWidget(r, cStep).insert(0, txt('max'))

                vTrig = self.getWidget(r, cTrig).get()
                self.getWidget(r, cTrig).config(values=list(map(lambda x:txt(x),triggerAxis.values())))
                self.getWidget(r, cTrig).delete(0, END)
                self.getWidget(r, cTrig).insert(0, txt(triggerAxis[inv_triggerAxis[vTrig]]))

    def showAbout(self):
        # messagebox.showinfo('Petoi Controller UI',
        #                     u'Petoi Controller for OpenCat\nOpen Source on GitHub\nCopyright © Petoi LLC\nwww.petoi.com')
        messagebox.showinfo(txt('titleVersion'), txt('msgVersion'))
        self.window.focus_force()

    def changeModel(self, model):
        if self.ready and model != self.model:
            self.configName = normalizeModelName(model)
            model = model.replace(' ', '')
            if 'Bittle' in model and model != "BittleX+Arm": # Bittle or Bittle X will be Bittle
                model = 'Bittle'
                self.model = copy.deepcopy(model)
            elif model == 'NybbleQ':
                self.model = copy.deepcopy('Nybble')
            else:
                self.model = copy.deepcopy(normalizeModelName(model))
            self.is6dof = self.model in ('Chero','Quaddle')
            self.postureTable = postureDict[self.model]
            self.framePosture.destroy()
            self.frameImage.destroy()
            self.frameController.destroy()
            self.sliders=list()
            self.values = list()
            self.controllerLabels = list()
            self.previousBinderValue = [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
            self.binderValue = list()
            self.binderButton=list()
            if self.OSname == 'win32':
                self.parameterSet = parameterWinSet[self.model]
            else:
                self.parameterSet = parameterMacSet[self.model]

            if self.model == 'BittleX+Arm':
                self.scaleNames = BittleRScaleNames
            elif self.is6dof:
                self.scaleNames = DoF6ScaleNames  # Use 6-DoF names for Chero-like models
            else:
                self.scaleNames = RegularScaleNames

            self.createController()

#            stt = NORMAL
#            for i in range(16):
#                 if i in NaJoints[self.model]:
#                     clr = 'light yellow'
#                 else:
#                     clr = 'yellow'
#                 self.sliders[i].config(state=stt, bg=clr)
#                 self.sliders[i].grid(row=i)
#                 self.binderButton[i * 2].config(state=stt)
#                 self.binderButton[i * 2 + 1].config(state=stt)

            self.createPosture()
            self.placeProductImage(model)
            self.restartSkillEditor()
            # Keep ardSerial / global logic (e.g. splitTaskForLargeAngles) aligned with the Model menu.
            config.model_ = self.configName.replace(' ', '')
            try:
                updatePostureTable()
            except Exception:
                pass

    def _spinbox_arrow_at(self, sb, x, y):
        try:
            elem = sb.identify(x, y)
            if elem in ('buttonup', 'buttondown'):
                return elem
        except Exception:
            pass
        try:
            w = sb.winfo_width()
            h = sb.winfo_height()
        except Exception:
            return None
        if w <= 0 or h <= 0 or x < w - 18:
            return None
        return 'buttonup' if y < h / 2.0 else 'buttondown'

    def _one_click_spinbox(self, sb):
        """One complete click (press + release) changes the value once; holding does not auto-repeat."""
        sb.configure(repeatdelay=0, repeatinterval=0)
        pending = {'arrow': None}

        def on_press(event):
            arrow = self._spinbox_arrow_at(sb, event.x, event.y)
            pending['arrow'] = arrow
            if arrow:
                return 'break'

        def on_release(event):
            arrow = pending['arrow']
            pending['arrow'] = None
            if not arrow:
                return
            try:
                sb.tk.call('tk::CancelRepeat')
            except Exception:
                pass
            try:
                sb.invoke(arrow)
            except Exception:
                pass

        sb.bind('<ButtonPress-1>', on_press, add='+')
        sb.bind('<ButtonRelease-1>', on_release, add='+')

    def addFrame(self, currentRow):
        singleFrame = Frame(self.scrollable_frame, borderwidth=1, relief=RAISED)

        vChecked = BooleanVar()
        loopCheck = Checkbutton(singleFrame, variable=vChecked, text=str(currentRow), onvalue=True, offvalue=False,
                                indicator=0, width=self.frameItemWidth[cLoop],
                                command=lambda idx=currentRow: self.setCheckBox(idx))
        loopCheck.grid(row=0, column=cLoop)
        tip(loopCheck, txt('tipLoop'))
        #        rowLabel = Label(singleFrame, text = str(currentRow), width = self.frameItemWidth[cLabel])
        #        rowLabel.grid(row=0, column=cLabel)

        setButton = Button(singleFrame, text='=',  # +txt('Set')
                           font='sans 14 bold', fg='blue',  # width=self.frameItemWidth[cSet],
                           command=lambda idx=currentRow: self.setFrame(idx))

        vStep = StringVar()
        spStep = Spinbox(singleFrame, width=self.frameItemWidth[cStep],
                values=('1', '2', '4', '8', '12', '16', '32', '48', '64', txt('max')), textvariable=vStep, wrap=True)
        spStep.grid(row=0, column=cStep)
        self._one_click_spinbox(spStep)

        vTrig = StringVar()
        spTrig = Spinbox(singleFrame, width=self.frameItemWidth[cTrig], values=list(map(lambda x:txt(x),triggerAxis.values())),
                         textvariable=vTrig, wrap=True)
        spTrig.grid(row=0, column=cTrig)
        self._one_click_spinbox(spTrig)

        vAngle = IntVar()
        spAngle = Spinbox(singleFrame, width=self.frameItemWidth[cAngle], from_=-128, to=127, textvariable=vAngle,
                wrap=True)
        spAngle.grid(row=0, column=cAngle)
        self._one_click_spinbox(spAngle)

        vDelay = IntVar()
        delayOption = list(range(0, 100, 50)) + list(range(100, 1000, 100)) + list(range(1000, 6001, 1000))

        spDelay = Spinbox(singleFrame, width=self.frameItemWidth[cDelay], values=delayOption, textvariable=vDelay,
                wrap=True)
        spDelay.grid(row=0, column=cDelay)
        self._one_click_spinbox(spDelay)

        vNote = StringVar()
        #        letters = string.ascii_lowercase + string.ascii_uppercase + string.digits
        #        vNote.set('note: '+ ''.join(random.choice(letters) for i in range(5)) )

        while True:
            note = random.choice(WORDS)
            if len(note) <= 5:
                break
        vNote.set(note + str(currentRow))  # 'note')
        color = rgbtohex(random.choice(range(64, 192)), random.choice(range(64, 192)), random.choice(range(64, 192)))
        Entry(singleFrame, width=self.frameItemWidth[cNote], fg=color, textvariable=vNote, bd=1).grid(row=0,
                                                                                                      column=cNote)

        delButton = Button(singleFrame, text='<', fg='red', width=self.frameItemWidth[cDel],
                           command=lambda idx=currentRow: self.delFrame(idx))

        addButton = Button(singleFrame, text='v', fg='green', width=self.frameItemWidth[cAdd],
                           command=lambda idx=currentRow: self.addFrame(idx + 1))

        setButton.grid(row=0, column=cSet)
        delButton.grid(row=0, column=cDel)
        addButton.grid(row=0, column=cAdd)

        self.updateButtonCommand(currentRow, 1)
        if currentRow == 0:
            newFrameData = copy.deepcopy(self.frameData)
        else:
            #            newFrameData = copy.deepcopy(self.frameList[currentRow - 1][2])
            newFrameData = copy.deepcopy(self.frameList[self.activeFrame][2])
            if self.activeFrame >= currentRow:
                self.activeFrame += 1
        newFrameData[3] = 0  # don't add the loop tag
        vStep.set('8')
        vDelay.set(0)

        self.frameList.insert(currentRow, [currentRow, singleFrame, newFrameData])
        self.changeButtonState(currentRow)
        singleFrame.grid(row=currentRow + 1, column=0)

    def delFrame(self, currentRow):
        self.frameList[currentRow][1].destroy()
        del self.frameList[currentRow]
        self.updateButtonCommand(currentRow, -1)
        if self.activeFrame == currentRow:
            if currentRow > 0:
                self.setFrame(self.activeFrame - 1)
            elif self.totalFrame > self.activeFrame:
                self.activeFrame += 1
                self.setFrame(self.activeFrame - 1)
        elif self.activeFrame > currentRow:
            #        if self.activeFrame >= currentRow:
            self.activeFrame -= 1
        if self.frameList == []:
            self.scrollable_frame.update()
            time.sleep(0.5)
            self.restartSkillEditor()

    def getWidget(self, row, idx):
        frame = self.frameList[row]
        widgets = frame[1].winfo_children()
        return widgets[idx]

    def updateButtonCommand(self, currentRow, shift):
        for f in range(currentRow, len(self.frameList)):
            frame = self.frameList[f]
            frame[0] += shift
            widgets = frame[1].winfo_children()
            #            widgets[cLabel].config(text = str(frame[0])) #set
            widgets[cLoop].config(text=str(frame[0]), command=lambda idx=frame[0]: self.setCheckBox(idx))
            widgets[cSet].config(command=lambda idx=frame[0]: self.setFrame(idx))  # set
            widgets[cDel].config(command=lambda idx=frame[0]: self.delFrame(idx))  # delete
            widgets[cAdd].config(command=lambda idx=frame[0]: self.addFrame(idx + 1))  # add
            frame[1].grid(row=frame[0] + 1)
        self.totalFrame += shift

    def changeButtonState(self, currentRow):
        if self.totalFrame > 0:
            self.getWidget(currentRow, cSet).config(text='=',  # +txt('Set')
                                                    font='sans 14 bold', fg='blue')
            if currentRow != self.activeFrame:
                if 0 <= self.activeFrame < self.totalFrame:
                    self.getWidget(self.activeFrame, cSet).config(text='=',  # +txt('Set')
                                                                  font='sans 12', fg='blue')
                self.activeFrame = currentRow
            self.originalAngle[0] = 0

    def transformToFrame(self, f):
        frame = self.frameList[f]

        indexedList = list()
        if self.is6dof:
            # For Chero-like, check only the actual joint positions
            chero_positions = [4, 5, 12, 13, 14, 15]  # joints 0,1,2,3,4,5 mapped to correct positions
            for i, pos in enumerate(chero_positions):
                if self.frameData[pos] != frame[2][pos]:
                    indexedList += [i, frame[2][pos]]
        else:
            for i in range(16):
                if self.frameData[4 + i] != frame[2][4 + i]:
                    indexedList += [i, frame[2][4 + i]]
        self.frameData = copy.deepcopy(frame[2])
        self.updateSliders(self.frameData)
        self.changeButtonState(f)

        if len(indexedList) > 10:
            if self.is6dof:
                # Send only the actual Chero-like joint positions
                cheroJoints = list(self.frameData[4:6]) + list(self.frameData[12:16])
                self.composeSend(ports, ['L', cheroJoints, 0.05])
            else:
                self.composeSend(ports, ['L', self.frameData[4:20], 0.05])  # Send 16 joints for other models
        elif len(indexedList):
            self.composeSend(ports, ['I', indexedList, 0.05])

    def setFrame(self, currentRow):
        frame = self.frameList[currentRow]
        if currentRow != self.activeFrame:
            self.transformToFrame(currentRow)
            self.frameController.update()

        else:
            for i in range(20):
                if frame[2][4 + i] != self.frameData[4 + i]:  # the joint that's changed
                    for f in range(currentRow + 1, self.totalFrame):
                        frame1 = self.frameList[f - 1]
                        frame2 = self.frameList[f]
                        if frame1[2][4 + i] == frame2[2][4 + i]:  # carry over to the next frame
                            frame2[2][4 + i] = self.frameData[4 + i]
                        else:
                            break
            #                frame[2][4+i] = self.frameData[4+i]
            frame[2][4:] = copy.deepcopy(self.frameData[4:])

            self.getWidget(currentRow, cSet).config(text='=',  # +txt('Set')
                                                    font='sans 14 bold', fg='blue')
        if self.totalFrame == 1:
            self.activeFrame = 0

    def closePop(self, popWin):
        popWin.destroy()

    def insert_val(self, e):
        e.insert(0, 'Hello World!')

    def clearSkillText(self):
        self.skillText.delete('1.0', 'end')

    def openFile(self, top):
        print('open')
        file = askopenfilename()
        if file:
            print(file)
            with open(file, 'r', encoding="utf-8") as f:
                self.clearSkillText()
                self.skillText.insert('1.0', f.read())
        top.after(1, lambda: top.focus_force())

    def loadSkillDataText(self, top):
        skillDataString = self.skillText.get('1.0', 'end')
        if len(skillDataString) == 1:
            messagebox.showwarning(title='Warning', message='Empty input!')
            print('Empty input!')
            top.after(1, lambda: top.focus_force())
            return
        self.restartSkillEditor()
        skillDataString = ''.join(skillDataString.split()).split('{')[1].split('}')[0].split(',')
        if skillDataString[-1] == '':
            skillDataString = skillDataString[:-1]
        skillData = list(map(int, skillDataString))
        print(skillData)

        if skillData[0] < 0:
            header = 7
            if self.is6dof:
                frameSize = 10  # 6 joints + 4 description values for Chero-like models
            else:
                frameSize = 20  # 16 joints + 4 description values for other models
            loopFrom, loopTo, repeat = skillData[4:7]
            self.vRepeat.set(repeat)
            copyFrom = 4
            self.gaitOrBehavior.set(txt('Behavior'))
        else:
            header = 4
            if skillData[0] == 1:  # posture
                if self.is6dof:
                    frameSize = 10  # 6 joints + 4 description values (Chero-like posture)
                else:
                    frameSize = 16
                copyFrom = 4
            else:  # gait
                if self.model == 'DoF16':
                    frameSize = 12
                    copyFrom = 8
                elif self.is6dof:
                    # Chero-like gait only needs 4 leg joints
                    frameSize = 4
                    copyFrom = None  # handled specially below
                else:
                    # Other 8-DoF gaits use 8 columns mapped to leg joints
                    frameSize = 8
                    copyFrom = 12
            self.gaitOrBehavior.set(txt('Gait'))
        if (len(skillData) - header) % abs(skillData[0]) != 0 or frameSize != (len(skillData) - header) // abs(
                skillData[0]):
            messagebox.showwarning(title='Warning', message='Wrong format!')
            print('Wrong format!')
            top.after(1, lambda: top.focus_force())
            return
        top.destroy()

        for f in range(abs(skillData[0])):
            if f != 0:
                self.addFrame(f)
            frame = self.frameList[f]
            # Save body angles from skillData[1] and skillData[2] to frame[2][0] and frame[2][1] (common for all models)
            frame[2][0] = skillData[1]  # body angle 1
            frame[2][1] = skillData[2]  # body angle 2
            
            if self.is6dof:
                # Distinguish between Behavior/Posture (10 cols) and Gait (4 cols)
                if frameSize == 10:
                    # For Chero-like behavior/posture: 6 joints + 4 description
                    dof6FData = skillData[header + frameSize * f:header + frameSize * (f + 1)]
                    # Chero-like joints 0,1 → DoF16 positions 0,1 (frame[2][4:6])
                    frame[2][4:6] = copy.deepcopy(dof6FData[:2])
                    # Chero-like joints 2,3,4,5 → DoF16 positions 8,9,10,11 (frame[2][12:16])
                    frame[2][12:16] = copy.deepcopy(dof6FData[2:6])
                    # Assign description values to positions 20-23
                    frame[2][20:24] = copy.deepcopy(dof6FData[6:10])
                else:
                    # Chero-like gait: 4 leg joints → map directly to DoF16 positions 8,9,10,11
                    gait4 = skillData[header + frameSize * f:header + frameSize * (f + 1)]
                    frame[2][12:16] = copy.deepcopy(gait4)
            else:
                frame[2][copyFrom:copyFrom + frameSize] = copy.deepcopy(
                    skillData[header + frameSize * f:header + frameSize * (f + 1)])
            if skillData[3] > 1:
                # Apply angle ratio to all joints first
                if self.is6dof:
                    if frameSize == 10:
                        # behavior/posture: scale both head (0,1) and legs (2..5)
                        frame[2][4:6] = list(map(lambda x: x * skillData[3], frame[2][4:6]))
                        frame[2][12:16] = list(map(lambda x: x * skillData[3], frame[2][12:16]))
                    else:
                        # gait: only 4 leg joints exist
                        frame[2][12:16] = list(map(lambda x: x * skillData[3], frame[2][12:16]))
                else:
                    frame[2][4:20] = list(map(lambda x: x * skillData[3], frame[2][4:20]))
                print(frame[2][4:24])
            
            # Special handling for Chero-like joint 0 (head pan) for behavior/posture only
            if self.is6dof and frameSize == 10:
                frame[2][4] = frame[2][4] * 2

            if skillData[0] < 0:
                if f == loopFrom or f == loopTo:
                    self.getWidget(f, cLoop).select()
                    frame[2][3] = 1
                else:
                    frame[2][3] = 0
                #                    print(self.getWidget(f, cLoop).get())
                self.getWidget(f, cStep).delete(0, END)
                if frame[2][20] == 0:
                    self.getWidget(f, cStep).insert(0, txt('max'))
                else:
                    self.getWidget(f, cStep).insert(0, frame[2][20])
                self.getWidget(f, cDelay).delete(0, END)
                self.getWidget(f, cDelay).insert(0, frame[2][21] * 50)

                self.getWidget(f, cTrig).delete(0, END)
                self.getWidget(f, cAngle).delete(0, END)
                self.getWidget(f, cTrig).insert(0, triggerAxis[frame[2][22]])
                self.getWidget(f, cAngle).insert(0, frame[2][23])

            else:
                self.getWidget(f, cStep).delete(0, END)
                self.getWidget(f, cStep).insert(0, txt('max'))
            self.activeFrame = f
        if self.totalFrame == 1:
            self.activeFrame = -1
        self.setFrame(0)

    def loadSkill(self,skillData):
        print(skillData)
        self.restartSkillEditor()
        if skillData[0] < 0:
            header = 7
            if self.is6dof:
                frameSize = 10  # 6 joints + 4 description values for Chero-like models
            else:
                frameSize = 20  # 16 joints + 4 description values for other models
            loopFrom, loopTo, repeat = skillData[4:7]
            self.vRepeat.set(repeat)
            copyFrom = 4
            self.gaitOrBehavior.set(txt('Behavior'))
        else:
            header = 4
            if skillData[0] == 1:  # posture
                if self.is6dof:
                    frameSize = 10  # 6 joints + 4 description values (Chero-like posture)
                else:
                    frameSize = 16
                copyFrom = 4
            else:  # gait
                if self.model == 'DoF16':
                    frameSize = 12
                    copyFrom = 8
                elif self.is6dof:
                    # Chero-like gait only needs 4 leg joints
                    frameSize = 4
                    copyFrom = None  # handled specially below
                else:
                    # Other 8-DoF gaits use 8 columns mapped to leg joints
                    frameSize = 8
                    copyFrom = 12
            self.gaitOrBehavior.set(txt('Gait'))
        if (len(skillData) - header) % abs(skillData[0]) != 0 or frameSize != (len(skillData) - header) // abs(
                skillData[0]):
            messagebox.showwarning(title='Warning', message='Wrong format!')
            print('Wrong format!')
            
            return
        
        for f in range(abs(skillData[0])):
            if f != 0:
                self.addFrame(f)
            frame = self.frameList[f]
            # Save body angles from skillData[1] and skillData[2] to frame[2][0] and frame[2][1] (common for all models)
            frame[2][0] = skillData[1]  # body angle 1
            frame[2][1] = skillData[2]  # body angle 2
            
            if self.is6dof:
                # Distinguish between Behavior/Posture (10 cols) and Gait (4 cols)
                if frameSize == 10:
                    # For Chero-like behavior/posture: 6 joints + 4 description
                    dof6FData = skillData[header + frameSize * f:header + frameSize * (f + 1)]
                    # Chero-like joints 0,1 → DoF16 positions 0,1 (frame[2][4:6])
                    frame[2][4:6] = copy.deepcopy(dof6FData[:2])
                    # Chero-like joints 2,3,4,5 → DoF16 positions 8,9,10,11 (frame[2][12:16])
                    frame[2][12:16] = copy.deepcopy(dof6FData[2:6])
                    # Assign description values to positions 20-23
                    frame[2][20:24] = copy.deepcopy(dof6FData[6:10])
                else:
                    # Chero-like gait: 4 leg joints → map directly to DoF16 positions 8,9,10,11
                    gait4 = skillData[header + frameSize * f:header + frameSize * (f + 1)]
                    frame[2][12:16] = copy.deepcopy(gait4)
            else:
                frame[2][copyFrom:copyFrom + frameSize] = copy.deepcopy(
                    skillData[header + frameSize * f:header + frameSize * (f + 1)])
            if skillData[3] > 1:
                # Apply angle ratio to all joints first
                if self.is6dof:
                    if frameSize == 10:
                        # behavior/posture: scale both head (0,1) and legs (2..5)
                        frame[2][4:6] = list(map(lambda x: x * skillData[3], frame[2][4:6]))
                        frame[2][12:16] = list(map(lambda x: x * skillData[3], frame[2][12:16]))
                    else:
                        # gait: only 4 leg joints exist
                        frame[2][12:16] = list(map(lambda x: x * skillData[3], frame[2][12:16]))
                else:
                    frame[2][4:20] = list(map(lambda x: x * skillData[3], frame[2][4:20]))
                print(frame[2][4:24])
            
            # Special handling for Chero-like joint 0 (head pan) for behavior/posture only
            if self.is6dof and frameSize == 10:
                frame[2][4] = frame[2][4] * 2

            if skillData[0] < 0:
                if f == loopFrom or f == loopTo:
                    self.getWidget(f, cLoop).select()
                    frame[2][3] = 1
                else:
                    frame[2][3] = 0
                #                    print(self.getWidget(f, cLoop).get())
                self.getWidget(f, cStep).delete(0, END)
                if frame[2][20] == 0:
                    self.getWidget(f, cStep).insert(0, txt('max'))
                else:
                    self.getWidget(f, cStep).insert(0, frame[2][20])
                self.getWidget(f, cDelay).delete(0, END)
                self.getWidget(f, cDelay).insert(0, frame[2][21] * 50)

                self.getWidget(f, cTrig).delete(0, END)
                self.getWidget(f, cAngle).delete(0, END)
                self.getWidget(f, cTrig).insert(0, txt(triggerAxis[frame[2][22]]))
                self.getWidget(f, cAngle).insert(0, frame[2][23])

            else:
                self.getWidget(f, cStep).delete(0, END)
                self.getWidget(f, cStep).insert(0, txt('max'))
            self.activeFrame = f
        if self.totalFrame == 1:
            self.activeFrame = -1
        self.setFrame(0)
        
    def loadSkillDataTextMul(self,top):
        skillDataString = self.skillText.get('1.0', 'end')
        if len(skillDataString) == 1:
            messagebox.showwarning(title='Warning', message='Empty input!')
            print('Empty input!')
            top.after(1, lambda: top.focus_force())
            return
        self.restartSkillEditor()
        skillNames = re.findall(r"int8_t\ .*\[\]",skillDataString)
        skillNames = [st[7:-2] for st in skillNames]
        skills = re.findall(r"\{[-\s\d\W,]+\}",skillDataString)
        def processing(st):
            lst = st[1:-1].split(',')
            if lst[-1] == '' or lst[-1].isspace():
                lst = lst[:-1]
            lst = list(map(int, [l.strip() for l in lst]))
            return lst
        self.skills = list(map(processing, skills))
        if len(self.skills) ==1:
            top.destroy()
            self.loadSkill(self.skills[0])
        else:
            assert len(skillNames) == len(self.skills)
            self.skillDic = dict(zip(skillNames,range(len(skillNames))))
            self.skillN = ([],[],[])
            for (n,s) in zip(skillNames,range(len(skillNames))):
                if self.skills[s][0] < 0:
                    self.skillN[2].append(n)
                elif self.skills[s][0] > 1:
                    self.skillN[1].append(n)
                else:
                    self.skillN[0].append(n)
            print(self.skillN)
            top.destroy()
            self.comboTop = Toplevel(self.window)
            self.comboTop.title(txt("Skill List"))
            typeLabel = Label(self.comboTop,text = txt("Type of skill"))
            typeLabel.grid(row=1,column=0)
            nameLabel = Label(self.comboTop,text = txt("Name of skill"))
            nameLabel.grid(row=1,column=1)
            values = []
            if len(self.skillN[0]):
                values.append(txt("Posture"))
            if len(self.skillN[1]):
                values.append(txt("Gait"))
            if len(self.skillN[2]):
                values.append(txt("Behavior"))
            self.typeComb = ttk.Combobox(self.comboTop,values=values,state='readonly')
            self.typeComb.grid(row=2, column=0)
            self.nameComb = ttk.Combobox(self.comboTop,values=[])
            self.nameComb.grid(row=2, column=1)
            def selectTy(event):
                V = self.typeComb.get()
                self.nameComb.set('')
                if V==txt("Posture"):
                    self.nameComb['values'] = self.skillN[0]
                elif V==txt("Gait"):
                    self.nameComb['values'] = self.skillN[1]
                else:
                    self.nameComb['values'] = self.skillN[2]
            def select():
                v = self.nameComb.get()
                print(v)
                if v=='':
                    print("No option selected")
                    return
                self.loadSkill(self.skills[self.skillDic[v]])
            
            self.typeComb.bind('<<ComboboxSelected>>',selectTy)
            Button(self.comboTop, text=txt('Cancel'), width=10, command=lambda: self.closePop(self.comboTop)).grid(row=3, column=1)
            Button(self.comboTop, text=txt('OK'), width=10, command=select).grid(row=3, column=0)
    def popImport(self):
        # Create a Toplevel window
        top = Toplevel(self.window)
        # top.geometry('+20+20')
        
        entryFrame = Frame(top)
        entryFrame.grid(row=1, column=0, columnspan=4, padx=10, pady=10)
        self.skillText = Text(entryFrame, width=120, spacing1=2)
        if self.model in ('Chero', 'Quaddle'):
            hiExample = """const int8_t hi[] PROGMEM ={
            -8,   0,   0,   2,
             2,   3,   3,
             0,   0,   0,   0,  10,  10,   8,   0,   0,   0,
             0,   0,   4,   4, -13, -13,   8,   0,   0,   0,
             0,   0,  15, -54,   7,  -2,   8,   0,   0,   0,
             0,   0,  15, -30,   7,  -2,   8,   0,   0,   0,
             0,   0,  -8,  15,   7, -22,   8,   1,   0,   0,
             0,   0,  10, -20,  65, -13,   4,   1,   0,   0,
             0,   0,  10,   2,  22,  34,   4,   0,   0,   0,
             0,   0,   5,   5,  12,  12,   8,   0,   0,   0,
        };"""
        elif self.model == 'Nybble':
            hiExample = """const int8_t hi[] PROGMEM ={
            -6, 0, 0, 1,
             2, 3, 3,
             0, -20, -65,   0,   0,   0,   0,   0,  30,  30, -90, -90,  60,  60,  45,  45,     8, 1, 0, 0,
             0, -20, -65,   0,   0,   0,   0,   0,  30,  50, -90, -74,  60,  43,  45,   5,     8, 2, 0, 0,
            35, -15, -86,   0,  -3,  -3,   3,   3, -75,  43, -85, -72,  40,  53,  60,   6,     8, 0, 0, 0,
            40, -10, -64,   0,  -3,  -3,   3,   3, -60,  41, -80, -74,  60,  53,  60,   6,     4, 0, 0, 0,
             0, -20, -65,   0,   0,   0,   0,   0,  30,  41, -90, -72,  60,  46,  45,   5,     8, 0, 0, 0,
             0,   0,   0,   0,   0,   0,   0,   0,  30,  30, -30, -30,  30,  30, -30, -30,    12, 0, 0, 0,
        };"""
        else:
            hiExample = """const int8_t hi[] PROGMEM ={
            -5,  0,   0, 1,
             1,  2,   3,
             0,-20, -60,   0,   0,   0,   0,   0,  35,  30, 120, 105,  75,  60, -40, -30,     4, 2, 0, 0,
            35, -5, -60,   0,   0,   0,   0,   0, -75,  30, 125,  95,  40,  75, -45, -30,    10, 0, 0, 0,
            40,  0, -35,   0,   0,   0,   0,   0, -60,  30, 125,  95,  60,  75, -45, -30,    10, 0, 0, 0,
             0,  0, -45,   0,  -5,  -5,  20,  20,  45,  45, 105, 105,  45,  45, -45, -45,     8, 0, 0, 0,
             0,  0,   0,   0,   0,   0,   0,   0,  30,  30,  30,  30,  30,  30,  30,  30,     5, 0, 0, 0,
        };"""
        self.skillText.insert('1.0', txt('exampleFormat') + '\n\n' + hiExample)
        self.skillText.grid(row=0, column=0)
        # Create an Entry Widget in the Toplevel window
        Button(top, text=txt('Open File'), width=10, command=lambda: self.openFile(top)).grid(row=0, column=0)
        Button(top, text=txt('Clear'), width=10, command=self.clearSkillText).grid(row=0, column=1)
        # Create a Button Widget in the Toplevel Window
        Button(top, text=txt('Cancel'), width=10, command=lambda: self.closePop(top)).grid(row=0, column=2)
#        Button(top, text=txt('OK'), width=10, command=lambda: self.loadSkillDataText(top)).grid(row=0, column=3)
        Button(top, text=txt('OK'), width=10, command=lambda: self.loadSkillDataTextMul(top)).grid(row=0, column=3)
        scrollY = Scrollbar(entryFrame, width=20, orient=VERTICAL)
        scrollY.grid(row=0, column=1, sticky='ns')
        scrollY.config(command=self.skillText.yview)
        self.skillText.config(yscrollcommand=scrollY.set)

        #        scrollX = Scrollbar(entryFrame, width = 20, orient = VERTICAL)
        #        scrollX.grid(row = 1, column = 0, sticky='ew')
        #        scrollX.config(command=self.skillText.xview)
        #        self.skillText.config(xscrollcommand=scrollX.set)
        entryFrame.columnconfigure(0, weight=1)
        entryFrame.rowconfigure(0, weight=1)
    
    def changeColor(self,i):
        colorTuple = askcolor(title="Tkinter Color Chooser")
        logger.debug(f"colorTuple: {colorTuple}")
        self.topEye.focus_force()  # the eye color edit window gets focus
        if (colorTuple[0] is not None) and (colorTuple[1] is not None):
            colors = list(colorTuple[0])
            self.colorHex = colorTuple[1]
            # for c in range(3):
            #     colors[c] //= 2    #it's not always returning interger.
            colors = list(map(lambda x: int(x), colors))  # colors have to be integer
            logger.debug(f"RGB: {colors}")
            if self.colorBinderValue.get():
                self.activeEye = 0
                self.eyeColors[0]=colors
                for c in range(2):
                    self.canvasFace.itemconfig(self.eyes[c], fill=self.colorHex)
                    self.eyeColors[c+1] = colors
                    self.eyeBtn[c].config(text = str(colors))
                self.composeSend(ports, ['C', colors+[0,3], 0])
            else:
                self.activeEye = i
                self.canvasFace.itemconfig(self.eyes[i], fill=self.colorHex)
                self.eyeColors[i+1] = colors
                self.eyeBtn[i].config(text = str(colors))
                self.composeSend(ports, ['C', colors+[i+1,3], 0])

    def changeEffect(self,e):
        if self.colorBinderValue.get():
            colors = self.eyeColors[self.activeEye+1]
            self.activeEye = 0
            self.eyeColors[0]=colors
            for c in range(2):
                self.canvasFace.itemconfig(self.eyes[c], fill=self.colorHex)
                self.eyeColors[c+1] = colors
                self.eyeBtn[c].config(text = str(colors))
            self.composeSend(ports, ['C', colors+[0, e], 0])
        else:
            colors = self.eyeColors[self.activeEye+1]
            self.eyeBtn[self.activeEye].config(text = str(colors))
            self.composeSend(ports, ['C', colors+[self.activeEye+1, e], 0])
        
    def popEyeColor(self):
        #E_RGB_ALL = 0
        #E_RGB_RIGHT = 1
        #E_RGB_LEFT = 2
        #
        #E_EFFECT_BREATHING = 0
        #E_EFFECT_ROTATE = 1
        #E_EFFECT_FLASH = 2
        #E_EFFECT_NONE = -1
        ledEffects = ['Breath','Rotate','Flash']
        effectDictionary = {
            'Breath':0,
            'Rotate':1,
            'Flash':2,
            }
        dia = 100
        crd = [10,10]
        gap = 40
        btShift = [100,25]
        width = dia*2 + gap + 2*crd[0]
        self.eyeColors = [[0,0,0],[0,0,0],[0,0,0]]
        self.activeEye = 0
        self.topEye = Toplevel(self.window)
        self.topEye.title('Eye Color Setter')
        self.topEye.geometry(str(width)+'x170+400+200')
        face = Frame(self.topEye)
        face.grid(row = 0,column = 0)
        self.canvasFace = Canvas(face,height=120)
        self.canvasFace.grid(row = 0,column = 0, columnspan = 2)
        eyeR = self.canvasFace.create_oval(crd[0], crd[1], crd[0]+dia, crd[1]+dia, outline="#000",
                    fill="#606060", width=2)
        eyeL = self.canvasFace.create_oval(crd[0]+dia+gap, crd[1], crd[0]+2*dia+gap, crd[1]+dia, outline="#000",
                    fill="#606060", width=2)
        self.eyes = [eyeR,eyeL]
        btR = Button(face,text=str(self.eyeColors[1]),width = 7, command=lambda:self.changeColor(0))
        btR.place(x=crd[0]+dia/2-btShift[0]/2,y=crd[1]+dia/2-btShift[1]/2)
        btL = Button(face,text=str(self.eyeColors[2]),width = 7, command=lambda:self.changeColor(1))
        btL.place(x=crd[0]+dia*3/2+gap-btShift[0]/2,y=crd[0]+dia/2-btShift[1]/2)
        self.eyeBtn = [btR,btL]
        self.colorBinderValue = BooleanVar()
        colorBinder = Checkbutton(face, text='<>', indicator=0, width=3,
                                         variable=self.colorBinderValue,onvalue=True, offvalue=False)
        colorBinder.place(x=crd[0]+dia+5,y=crd[1]+dia/2-btShift[1]/2)
        
        btnsEff = Frame(face)
        btnsEff.grid(row = 1,column = 0)
        if self.OSname == 'win32':
            wValue = 5
        else:
            wValue = 3
        for e in range(len(effectDictionary)):
            Button(btnsEff,text=txt(list(effectDictionary.keys())[e]),width = wValue,command = lambda eff=list(effectDictionary.values())[e]:self.changeEffect(eff)).grid(row = 0,column = e)
        Button(btnsEff,text=txt('Meow'),width = wValue,command = lambda :self.composeSend(ports, ['u', 0])).grid(row = 0,column = 3)
        self.topEye.focus_force()  # the eye color edit window gets focus
        self.topEye.mainloop()

    def playThread(self):
        self.playStop = False
        self.buttonPlay.config(text=txt('Stop'), fg='red', command=self.stop)
        t = threading.Thread(target=self.play)
        t.start()

    def play(self):
        if self.activeFrame + 1 == self.totalFrame:
            self.getWidget(self.activeFrame, cSet).config(text='=',  # +txt('Set')
                                                          font='sans 12')
            self.activeFrame = 0
        for f in range(self.activeFrame, self.totalFrame):
            if self.playStop:
                break

            self.transformToFrame(f)

        self.buttonPlay.config(text=txt('Play'), fg='green', command=self.playThread)
        self.playStop = False

    def stop(self):
        self.buttonPlay.config(text=txt('Play'), fg='green', command=self.playThread)
        self.playStop = True

    def mirrorAngles(self, singleFrame):
        if self.is6dof:
            # Chero/Mini stores 6 joints at frame indices 4,5 and 12..15 (not 4..9).
            if len(singleFrame) > 15:
                # Mirror head pan (joint 0) at frame[4]; head tilt at frame[5] unchanged.
                singleFrame[4] = -singleFrame[4]
                # Swap left/right pairs for limb joints at frame[12:16].
                singleFrame[12], singleFrame[13] = singleFrame[13], singleFrame[12]
                singleFrame[14], singleFrame[15] = singleFrame[15], singleFrame[14]
        else:
            # Original logic for 16-joint models
            singleFrame[1] = -singleFrame[1]
            singleFrame[4] = -singleFrame[4]
            singleFrame[4 + 2] = -singleFrame[4 + 2]
            for i in range(4, 16, 2):
                singleFrame[4 + i], singleFrame[4 + i + 1] = singleFrame[4 + i + 1], singleFrame[4 + i]
                
        if len(singleFrame) > 22 and abs(singleFrame[22]) == 2:
            singleFrame[22] = -singleFrame[22]
            singleFrame[23] = -singleFrame[23]

    def generateMirrorFrame(self):
        if self.is6dof:
            # For Chero-like, mirror the 6-axis values at indices 6 and 9 (corresponding to Y and roll)
            if len(self.values) > 6 + 2:  # 6 joints + at least 3 axis values
                self.values[6 + 2].set(-1 * self.values[6 + 2].get())  # Y axis
            if len(self.values) > 6 + 5:  # 6 joints + at least 6 axis values
                self.values[6 + 5].set(-1 * self.values[6 + 5].get())  # Roll axis
        else:
            # Original logic for other models
            self.values[16 + 2].set(-1 * self.values[16 + 2].get())
            self.values[16 + 5].set(-1 * self.values[16 + 5].get())
            
        self.mirrorAngles(self.originalAngle)
        self.mirrorAngles(self.frameData)
        self.updateSliders(self.frameData)
        self.indicateEdit()
        self.frameController.update()
        
        if self.is6dof:
            # Send only the actual Chero-like joint positions
            cheroJoints = list(self.frameData[4:6]) + list(self.frameData[12:16])
            self.composeSend(ports, ['L', cheroJoints, 0.05])
        else:
            self.composeSend(ports, ['L', self.frameData[4:20], 0.05])
        
    def popCreator(self):
        self.creatorWin = Toplevel(self.window)
        self.creatorWin.title(txt("Creator Information"))
        self.creatorWin.geometry('216x110+500+400')

        fmCreInfo = ttk.Frame(self.creatorWin)    # relief=GROOVE to draw border
        fmCreInfo.grid(ipadx=3, ipady=3, padx=3, pady=5, sticky=W + E)

        # creator label and entry
        creator_label = Label(fmCreInfo, text=txt('Creator'))
        creator_label.grid(row=0, column=0, padx=2, pady=6, sticky=W)
        self.creator_entry = Entry(fmCreInfo, textvariable=self.creator, font=('Arial', 10), foreground='blue', background='white')
        self.creator_entry.grid(row=0, column=1,padx=2, pady=6, sticky=W)

        # location label and entry
        location_label = Label(fmCreInfo, text=txt('Location'))
        location_label.grid(row=1, column=0, padx=2, pady=3, sticky=W)
        self.location_entry = Entry(fmCreInfo, textvariable=self.location, font=('Arial', 10), foreground='blue', background='white')
        self.location_entry.grid(row=1, column=1, padx=2, pady=3, sticky=W)

        fmCreInfo.columnconfigure(0, weight=1)  # set column width
        fmCreInfo.columnconfigure(1, weight=3)  # set column width

        # saveID button
        saveID_button = Button(fmCreInfo, text=txt('Save'), command=self.saveID)
        saveID_button.grid(row=2, columnspan=2, padx=3, pady=6, sticky=W + E)

        self.creatorWin.protocol('WM_DELETE_WINDOW', self.saveID)
        
    def saveID(self):
        creatorValue = self.creator_entry.get()
        locationValue = self.location_entry.get()
        if creatorValue == '':
            messagebox.showwarning(txt('Warning'), txt('InputCreator'))
            self.creatorWin.after(1, lambda: self.creatorWin.focus_force())
            self.creator_entry.focus()  # force the entry to get focus
            return False
        else:
            self.creator.set(creatorValue)

        if locationValue == '':
            messagebox.showwarning(txt('Warning'), txt('InputLocation'))
            self.creatorWin.after(1, lambda: self.creatorWin.focus_force())
            self.location_entry.focus()  # force the entry to get focus
            return False
        else:
            self.location.set(locationValue)

        print("Creator:", self.creator.get())
        print("Location:", self.location.get())

        self.configuration = self.configuration[:6] + [self.creator.get(), self.location.get()]

        self.saveConfig(defaultConfPath)
        self.creatorInfoAcquired = True
        logger.debug(f"saveID, self.creatorInfoAcquired: {self.creatorInfoAcquired}")
        self.creatorWin.destroy()

        
    def saveConfig(self, filename):
        self.configuration = [self.defaultLan, self.configName, self.defaultPath, self.defaultSwVer, self.defaultBdVer,
                                  self.defaultMode, self.configuration[6], self.configuration[7]]

        saveConfigToFile(self.configuration, filename)


    def getCreatorInfo(self, modifyQ):
        # self.creatorInfoAcquired = True
        try:
            with open(defaultConfPath, "r", encoding="utf-8") as f:
                lines = f.readlines()
                # f.close()
            lines = [line.split('\n')[0] for line in lines]    # remove the '\n' at the end of each line
            defaultLan = self.defaultLan
            defaultModel = self.configName
            defaultPath = lines[2]
            defaultSwVer = lines[3]
            defaultBdVer = lines[4]
            defaultMode = lines[5]

            if len(lines) >= 8:
                self.creator.set(lines[6])
                self.location.set(lines[7])
                self.creatorInfoAcquired = True
                self.configuration = [defaultLan, defaultModel, defaultPath, defaultSwVer, defaultBdVer, defaultMode,
                                      lines[6], lines[7]]
                logger.debug(f"getCreatorInfo, self.creatorInfoAcquired: {self.creatorInfoAcquired}")
                if modifyQ is True:
                    self.popCreator()
            else:
                self.creator.set(self.defaultCreator)
                self.location.set(self.defaultLocation)
                self.creatorInfoAcquired = False
                self.configuration = [defaultLan, defaultModel, defaultPath, defaultSwVer, defaultBdVer, defaultMode,
                                      self.defaultCreator, self.defaultLocation]
                self.popCreator()
                
        except Exception as e:
            print(e)
            print('Create configuration file')
            defaultLan = self.defaultLan
            defaultModel = self.configName
            defaultPath = releasePath[:-1]
            defaultSwVer = '2.0'
            defaultBdVer = NyBoard_version
            defaultMode = 'Standard'
            self.configuration = [defaultLan, defaultModel, defaultPath, defaultSwVer, defaultBdVer, defaultMode,
                                  self.defaultCreator, self.defaultLocation]
            self.creatorInfoAcquired = False
            self.popCreator()
        
    def export(self):
        self.getCreatorInfo(False)
        logger.debug(f"export, self.creatorInfoAcquired: {self.creatorInfoAcquired}")
        if not self.creatorInfoAcquired:
            return  # to avoid a bug that the creator window won't open until the file saver is cloesd

        logger.info(f"Creator: {self.creator.get()}")
        logger.info(f"Location: {self.location.get()}")
        files = [('Text Document', '*.md'),
                 ('Python Files', '*.py'),
                 ('All Files', '*.*'),
                 ]
        file = asksaveasfile(filetypes=files, defaultextension='.md')

        # Store original activeFrame for special handling
        originalActiveFrame = self.activeFrame
        
        if self.activeFrame + 1 == self.totalFrame:
            self.getWidget(self.activeFrame, cSet).config(text='=',  # +txt('Set')
                                                          font='sans 12')
            self.window.update()
            self.activeFrame = 0
        skillData = list()
        loopStructure = list()
        period = self.totalFrame
        if self.model == 'DoF16':
            frameSize = 12
            copyFrom = 8
        elif self.is6dof:
            # Default to gait mapping; will be overridden for Behavior/Posture below
            frameSize = 4  # Chero-like gait: 4 leg joints only
            copyFrom = 12
        else:
            frameSize = 8
            copyFrom = 12
        if self.gaitOrBehavior.get() == txt('Behavior'):
            period = -period
            copyFrom = 4
            if self.is6dof:
                frameSize = 10  # 6 joints + 4 description values
            else:
                frameSize = 20
        if self.totalFrame == 1:
            period = 1
            copyFrom = 4
            if self.is6dof:
                frameSize = 10  # 6 joints + 4 description values
            else:
                frameSize = 16
        angleRatio = 1
        inv_triggerAxis = {txt(v): k for k, v in triggerAxis.items()}
        for f in range(0, self.totalFrame):
            frame = self.frameList[f]
            self.frameData = copy.deepcopy(frame[2])
            if self.is6dof:
                # For Chero-like, head pan (joint 0) is handled separately and should NOT trigger global angleRatio
                # Check only joints 1..5 for global scaling
                cheroNonHead = [self.frameData[5]] + list(self.frameData[12:16])  # joint 1 + legs 2..5
                if len(cheroNonHead) and (max(cheroNonHead) > 125 or min(cheroNonHead) < -125):
                    angleRatio = 2
            else:
                if max(self.frameData[4:20]) > 125 or min(self.frameData[4:20]) < -125:
                    angleRatio = 2
            if self.frameData[3] == 1:
                loopStructure.append(f)
            if self.getWidget(f, cStep).get() == txt('max') or int(self.getWidget(f, cStep).get())>127:
                self.frameData[20] = 0
            else:
                self.frameData[20] = int(self.getWidget(f, cStep).get())
            self.frameData[21] = max(min(int(self.getWidget(f, cDelay).get()) // 50,127),0)
            self.frameData[22] = int(inv_triggerAxis[self.getWidget(f, cTrig).get()])
            self.frameData[23] = max(min(int(self.getWidget(f, cAngle).get()),127),-128)
            if self.mirror:
                self.mirrorAngles(self.frameData)
            self.updateSliders(self.frameData)
            self.changeButtonState(f)
            self.frameController.update()
            if self.is6dof and frameSize == 10:
                # Behavior/Posture for Chero-like: 6 joints + 4 description values
                cheroJoints = list(self.frameData[4:6]) + list(self.frameData[12:16])
                dof6FData = cheroJoints + list(self.frameData[20:24])
                skillData.append(dof6FData)
            else:
                # Gait (including Chero 4-col) and other models use slice
                skillData.append(self.frameData[copyFrom: copyFrom + frameSize])
        print(skillData)
        if period == 1:
            print(self.frameData[4:20])
            self.composeSend(ports, ['L', self.frameData[4:20], 0.05])
            return
        # Always handle Chero-like head pan (joint 0) separately: if exceeding range, divide by 2 for export only
        if self.is6dof and frameSize == 10:
            for r in skillData:
                if r[0] > 125 or r[0] < -125:
                    r[0] = r[0] // 2

        if angleRatio == 2:
            for r in skillData:
                if frameSize == 10:
                    if self.is6dof:
                        # Only scale joints 1..5; joint 0 already handled above and should not affect angleRatio
                        r[1:6] = list(map(lambda x: x // angleRatio, r[1:6]))
                    else:
                        r[:6] = list(map(lambda x: x // angleRatio, r[:6]))
                elif frameSize == 8 or frameSize == 12 or frameSize == 4:
                    r[:] = list(map(lambda x: x // angleRatio, r))
                elif frameSize == 20:
                    r[:16] = list(map(lambda x: x // angleRatio, r[:16]))
        if len(loopStructure) < 2:
            loopStructure = [0,0]
        if len(loopStructure) > 2:
            for l in range(1, len(loopStructure) - 1):
                f = loopStructure[l]
                frame = self.frameList[f]
                frame[2][3] = 0
                self.getWidget(f, cLoop).deselect()
            self.frameRowScheduler.update()

        # Get body angles from the first frame (they should be the same for all frames)
        bodyAngle1 = 0
        bodyAngle2 = 0
        if len(self.frameList) > 0:
            bodyAngle1 = self.frameList[0][2][0]  # body angle 1
            bodyAngle2 = self.frameList[0][2][1]  # body angle 2
        
        print('{')
        print('{:>4},{:>4},{:>4},{:>4},'.format(*[period, bodyAngle1, bodyAngle2, angleRatio]))
        if period < 0 and self.gaitOrBehavior.get() == txt('Behavior'):
            print('{:>4},{:>4},{:>4},'.format(*[loopStructure[0], loopStructure[-1], self.loopRepeat.get()]))
        for row in skillData:
            print(('{:>4},' * frameSize).format(*row))
        print('};')

        if file:
#            print(file.name)
            x = datetime.datetime.now()
            modeName = self.model
            fileData = '# ' + file.name.split('/')[-1].split('.')[0] + '\n'
            fileData += 'Note: '+'You may add a short description/instruction here.\n\n'
            fileData += 'Model: ' + modeName + '\n\n'
            fileData += 'Creator: ' + self.creator.get() + '\n\n'
            fileData += 'Location: ' + self.location.get() + '\n\n'
            fileData += 'Date: ' + x.strftime("%b")+' '+x.strftime("%d")+', '+x.strftime("%Y") + '\n\n'
            fileData += '# [Demo](www.youtube.com) You can modify the link in the round brackets\n\n'
            fileData += '# Token\nK\n\n'
            fileData += '# Data\n{\n' + '{:>4},{:>4},{:>4},{:>4},\n'.format(*[period, bodyAngle1, bodyAngle2, angleRatio])
            if period < 0 and self.gaitOrBehavior.get() == txt('Behavior'):
                fileData += '{:>4},{:>4},{:>4},\n'.format(*[loopStructure[0], loopStructure[-1], self.loopRepeat.get()])
            logger.debug(f"skillData: {skillData}")
            for row in skillData:
                logger.debug(f"row: {row}")
                logger.debug(f"frameSize: {frameSize}")
                fileData += ('{:>4},' * frameSize).format(*row)
                fileData += '\n'
            fileData += '};'

            # the file in the config directory will be saved automatically
            filePathName = configDir + separation + 'SkillLibrary' + separation + modeName + separation + file.name.split('/')[-1]
            logger.debug(f"fileName is: {filePathName}")

            filePathList = [file.name, filePathName]
            for filePath in filePathList:
                if filePath == filePathName:
                    modelDir = configDir + separation + 'SkillLibrary' + separation + modeName
                    makeDirectory(modelDir)
                try:
                    with open(filePath, 'w+', encoding="utf-8") as f:
                        f.write(fileData)
                        time.sleep(0.1)
                    logger.info(f"save successfully: {filePath}")
                except Exception as e:
                    logger.info(f"save failed:{e}")
                    return False

        if self.gaitOrBehavior.get() == txt('Behavior'):
            skillData.insert(0, [loopStructure[0], loopStructure[-1], int(self.loopRepeat.get())])
        skillData.insert(0, [period, bodyAngle1, bodyAngle2, angleRatio])
        
        # Handle special case: when activeFrame is in middle, create partial data for robot
        isMiddleFrame = originalActiveFrame != 0 and originalActiveFrame + 1 != self.totalFrame and originalActiveFrame < self.totalFrame
        if isMiddleFrame:
            # Calculate partial parameters
            partialPeriod = self.totalFrame - originalActiveFrame
            if period < 0:  # Behavior
                partialPeriod = -partialPeriod
                
                # Adjust loop parameters
                partialLoopStart = max(0, loopStructure[0] - originalActiveFrame)
                partialLoopEnd = max(0, loopStructure[1] - originalActiveFrame)
                partialRepeat = int(self.loopRepeat.get()) if loopStructure[1] >= originalActiveFrame else 0
                
                # Build partial array: [header, loop_info, frames_from_activeFrame...]
                partialSkillData = [[partialPeriod, bodyAngle1, bodyAngle2, angleRatio], [partialLoopStart, partialLoopEnd, partialRepeat]] + skillData[2 + originalActiveFrame:]
            else:  # Gait
                # Build partial array: [header, frames_from_activeFrame...]
                partialSkillData = [[partialPeriod, bodyAngle1, bodyAngle2, angleRatio]] + skillData[1 + originalActiveFrame:]
            
            flat_list = [item for sublist in partialSkillData for item in sublist]
        else:
            # Normal case: send complete array
            flat_list = [item for sublist in skillData for item in sublist]
        print("Sending to robot:", flat_list)

        self.composeSend(ports, ['i', 0.1])
        res = self.composeSend(ports, ['K', flat_list, 0], 0)
        print(res)

    def restartSkillEditor(self):
        for f in self.frameList:
            f[1].destroy()
        self.frameList.clear()
        # Reset frameData including body angles (positions 0,1) to 0
        self.frameData = [0, 0, 0, 0,  # body angles (0,1) and other data (2,3)
                          0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
                          8, 0, 0, 0, ]
        self.totalFrame = 0
        self.activeFrame = 0
        self.addFrame(0)
        self.vRepeat.set(0)
    #        self.window.update()
    #        self.setPose('calib')

    def indicateEdit(self):
        frame = self.frameList[self.activeFrame]
        if frame[2] != self.frameData:
            self.getWidget(self.activeFrame, cSet).config(text='!'  # + txt('Save')
                                                          , font='sans 14 bold', fg='red')
        #            print('frm',frame[2])
        #            print('dat',self.frameData)
        else:
            self.getWidget(self.activeFrame, cSet).config(text='=',  # +txt('Set')
                                                          font='sans 14 bold', fg='blue')

    def setCheckBox(self, currentRow):
        frame = self.frameList[currentRow]
        if frame[2][3] == 0:
            frame[2][3] = 1
        else:
            frame[2][3] = 0

    def unbindAll(self):
        totalJoints = 6 if self.is6dof else 16
        for i in range(totalJoints):
            self.binderValue[i].set(0)
            self.previousBinderValue[i] = 0
            self.changeRadioColor(i, 0)
        self.controllerLabels[1].config(fg='blue')

    def changeRadioColor(self, joint, value):  # -1, 0, 1
        # For Chero-like, only process the 6 joints
        if self.is6dof:
            if joint >= 6:
                return  # Skip invalid joints for Chero-like
        else:
            # For other models, check if joint is valid
            if joint >= 16:
                return
                
        if value:
            self.binderButton[joint * 2 + (1 - value) // 2].configure(background='red')
            self.binderButton[joint * 2 + (value + 1) // 2].configure(background='light blue')
        else:
            self.binderButton[joint * 2].configure(background='light blue')
            self.binderButton[joint * 2 + 1].configure(background='light blue')
        self.binderButton[joint * 2].update()
        self.binderButton[joint * 2 + 1].update()
        
        # Check if any binder is active
        if self.is6dof:
            # For Chero-like, only check the 6 joints
            hasActiveBinder = any(self.previousBinderValue[i] != 0 for i in range(6))
        else:
            # For other models, check all 16 joints
            hasActiveBinder = 1 in self.previousBinderValue or -1 in self.previousBinderValue
            
        if hasActiveBinder:
            self.controllerLabels[1].config(fg='red')
        else:
            self.controllerLabels[1].config(fg='blue')

    def updateRadio(self, joint):
        # For Chero-like, only process the 6 joints
        if self.is6dof:
            if joint >= 6:
                return  # Skip invalid joints for Chero-like
        else:
            # For other models, check if joint is valid
            if joint >= 16:
                return
                
        if self.previousBinderValue[joint] == self.binderValue[joint].get():
            self.binderValue[joint].set(0)
        self.previousBinderValue[joint] = self.binderValue[joint].get()
        self.changeRadioColor(joint, self.binderValue[joint].get())

    def setAngle(self, idx, value):
        if self.ready == 1:
            value = int(value)
            
            # For Chero-like, process the 6 joints with correct mapping
            if self.is6dof:
                if idx >= 6:
                    return  # Skip invalid joints for Chero-like
                
                # Map Chero-like joint index to correct frame position
                if idx < 2:
                    frame_idx = 4 + idx  # joints 0,1 → positions 4,5
                else:
                    frame_idx = 12 + (idx - 2)  # joints 2,3,4,5 → positions 12,13,14,15
                
                if self.binderValue[idx].get() == 0:
                    self.frameData[frame_idx] = value
                    if -126 < value < 126:
                        logger.debug("Sending I command for Chero-like joint %s: I %s %s", idx, idx, value)
                        self.composeSend(ports, ['I', [idx, value], 0.05])
                    else:
                        # Special handling for Chero-like joint 0 (head pan) - use m0 command for large angles
                        if idx == 0:
                            # Send ASCII 'm' with the original angle (no division by 2)
                            adjusted_angle = value
                            logger.debug("Sending m command for Chero-like head pan joint 0: m 0 %s", adjusted_angle)
                            self.composeSend(ports, ['m', [0, adjusted_angle], 0.05])
                        else:
                            logger.debug("Sending i command for Chero-like joint %s: i %s %s", idx, idx, value)
                            self.composeSend(ports, ['i', [idx, value], 0.05])
                else:
                    diff = value - self.frameData[frame_idx]
                    indexedList = list()
                    for i in range(6):  # Only check the 6 Chero-like joints
                        if self.binderValue[i].get():
                            # Map each Chero-like joint to correct frame position
                            if i < 2:
                                joint_frame_idx = 4 + i
                            else:
                                joint_frame_idx = 12 + (i - 2)
                            self.frameData[joint_frame_idx] += diff * self.binderValue[i].get() * self.binderValue[idx].get()
                            indexedList += [i, self.frameData[joint_frame_idx]]
                            
                    if len(indexedList) > 10:
                        # Send only the actual Chero-like joint positions
                        cheroJoints = list(self.frameData[4:6]) + list(self.frameData[12:16])
                        
                        # Check if joint 0 (head pan) has large angle
                        if cheroJoints[0] < -125 or cheroJoints[0] > 125:
                            joint0_angle = cheroJoints[0]
                            # Clamp joint 0 to valid range for L command
                            cheroJoints[0] = max(min(joint0_angle, 125), -125)
                            logger.debug("Sending L command with clamped joint 0, then m command for large angle")
                            self.composeSend(ports, ['L', cheroJoints, 0.01])  # Send L command first with short delay
                            # Then send separate m command for joint 0 with correct large angle
                            adjusted_angle = joint0_angle
                            logger.debug("Sending m command for Chero-like head pan joint 0: m 0 %s", adjusted_angle)
                            self.composeSend(ports, ['m', [0, adjusted_angle], 0.05])
                        else:
                            logger.debug("Sending L command for all Chero-like joints: L %s", cheroJoints)
                            self.composeSend(ports, ['L', cheroJoints, 0.05])
                    elif len(indexedList):
                        # Check if Chero-like joint 0 has large angle and handle separately
                        large_angle_joints = []
                        normal_joints = []
                        
                        for i in range(0, len(indexedList), 2):
                            joint_idx = indexedList[i]
                            joint_angle = indexedList[i + 1]
                            
                            if joint_idx == 0 and (joint_angle < -125 or joint_angle > 125):
                                # Handle Chero-like joint 0 with large angle using m command (no division by 2)
                                adjusted_angle = joint_angle
                                logger.debug("Sending m command for bound Chero-like head pan joint 0: m 0 %s", adjusted_angle)
                                self.composeSend(ports, ['m', [0, adjusted_angle], 0.05])
                            else:
                                normal_joints.extend([joint_idx, joint_angle])
                        
                        # Send normal joints with I command if any remain
                        if normal_joints:
                            logger.debug("Sending I command for bound Chero joints: I %s", normal_joints)
                            self.composeSend(ports, ['I', normal_joints, 0.05])
            else:
                # Original logic for other models
                if self.binderValue[idx].get() == 0:
                    self.frameData[4 + idx] = value
                    if -126 < value < 126:
                        self.composeSend(ports, ['I', [idx, value], 0.05])
                    else:
                        self.composeSend(ports, ['i', [idx, value], 0.05])
                else:
                    diff = value - self.frameData[4 + idx]
                    indexedList = list()
                    for i in range(16):
                        if self.binderValue[i].get():
                            self.frameData[4 + i] += diff * self.binderValue[i].get() * self.binderValue[idx].get()
                            indexedList += [i, self.frameData[4 + i]]
                            
                    if len(indexedList) > 10:
                        self.composeSend(ports, ['L', self.frameData[4:20], 0.05])
                    else:
                        if len(indexedList):
                            self.composeSend(ports, ['I', indexedList, 0.05])

            self.indicateEdit()
            self.updateSliders(self.frameData)

    def set6Axis(self, i, value):  # a more precise function should be based on inverse kinematics
        value = int(value)
        if self.ready == 1:
            #            self.composeSend(ports, ['t', [i, value], 0.0])
            if self.originalAngle[0] == 0:
                self.originalAngle[4:20] = copy.deepcopy(self.frameData[4:20])
                self.originalAngle[0] = 1
            positiveGroup = []
            negativeGroup = []
            if 'Bittle' in self.model:
                self.model = 'Bittle'

            if i == 0:  # ypr
                positiveGroup = []
                negativeGroup = []
            elif i == 1:  # pitch
                if jointConfig[self.model] == '>>':
                    positiveGroup = [1, 4, 5, 8, 9, 14, 15]
                    negativeGroup = [2, 6, 7, 10, 11, 12, 13]
                else:
                    positiveGroup = [1, 4, 5, 8, 9, 10, 11,]
                    negativeGroup = [6, 7, 12, 13, 14, 15]
            elif i == 2:  # roll
                if jointConfig[self.model] == '>>':
                    positiveGroup = [4, 7, 8, 11, 13, 14]
                    negativeGroup = [0, 5, 6, 9, 10, 12, 15]
                else:
                    positiveGroup = [4, 7, 8, 10, 13, 15]
                    negativeGroup = [0, 2, 5, 6, 9, 11, 12, 14]
            elif i == 3:  # Spinal
                if jointConfig[self.model] == '>>':
                    positiveGroup = [8, 9, 10, 11, 12, 13, 14, 15]
                    negativeGroup = []
                else:
                    positiveGroup = [8, 9, 10, 11, 12, 13, 14, 15]
                    negativeGroup = []

            elif i == 4:  # Height
                if jointConfig[self.model] == '>>':
                    positiveGroup = [12, 13, 14, 15]
                    negativeGroup = [8, 9, 10, 11, ]
                else:
                    positiveGroup = [12, 13, 10, 11, ]
                    negativeGroup = [8, 9, 14, 15]
            elif i == 5:  # Sideway
                if jointConfig[self.model] == '>>':
                    positiveGroup = []
                    negativeGroup = []

            for j in range(16):
                leftQ = (j - 1) % 4 > 1
                frontQ = j % 4 < 2
                upperQ = j / 4 < 3
                factor = 1
                if j > 3:
                    if not upperQ:
                        factor = 2
                    else:
                        factor = 1
                    if i == 1:
                        if jointConfig[self.model] == '>>':
                            if upperQ:
                                if frontQ:
                                    if value < 0:
                                        factor = 0
                                else:
                                    factor *= 2
                                    
                        if jointConfig[self.model] == '><':
                            if upperQ:
                                factor /= 3
                            
                    if i == 2:
                        if (value > 0 and not leftQ) or (value < 0 and leftQ):
                            factor /= 2

                if j in positiveGroup:
                    self.frameData[4 + j] = self.originalAngle[4 + j] + int(value * factor)
                if j in negativeGroup:
                    self.frameData[4 + j] = self.originalAngle[4 + j] - int(value * factor)

            self.composeSend(ports, ['L', self.frameData[4:20], 0.05])
            self.updateSliders(self.frameData)
            self.indicateEdit()


    def sendCmd(self,event=None):
        if self.ready == 1:
            serialCmd = self.newCmd.get()
            logger.debug(f'serialCmd={serialCmd}')
            if serialCmd != '':
                try:
                    token = serialCmd[0]
                    if token == 'S': #send everything as a string
                        self.composeSend(ports, [serialCmd[1:], 1])
                    else:
                        cmdList = serialCmd[1:].replace(',',' ').split()
                        if len(cmdList) <= 1:
                            self.composeSend(ports, [serialCmd, 1])
                        else:
                            cmdList = list(map(lambda x:int(x),cmdList))
                            self.composeSend(ports, [token, cmdList, 1])
                        self.newCmd.set('')
                except Exception as e:
                    logger.info("Exception")
                    print("Illegal input!")
                    raise e

    def setPose(self, pose):
        if self.ready == 1:
            self.getWidget(self.activeFrame, cNote).delete(0, END)
            self.getWidget(self.activeFrame, cNote).insert(0, pose + str(self.activeFrame))
            
            if self.is6dof:
                # For Chero-like, posture data format: [1, 0, 0, 1, joint0, joint1, joint2, joint3, joint4, joint5]
                dof6Posture = self.postureTable[pose]
                # Extract the 6 joint values (indices 4-9 in posture data)
                joint_values = dof6Posture[4:10]  # Get the 6 joint values
                
                # Map to correct frameData positions
                self.frameData[4] = joint_values[0]   # joint 0 → position 4
                self.frameData[5] = joint_values[1]   # joint 1 → position 5
                self.frameData[12] = joint_values[2]  # joint 2 → position 12
                self.frameData[13] = joint_values[3]  # joint 3 → position 13
                self.frameData[14] = joint_values[4]  # joint 4 → position 14
                self.frameData[15] = joint_values[5]  # joint 5 → position 15
                
                # Create a safe angles array for updateSliders
                safe_angles = [0] * 24  # Ensure enough space
                safe_angles[4:6] = joint_values[0:2]    # joints 0,1
                safe_angles[12:16] = joint_values[2:6]  # joints 2,3,4,5
                self.updateSliders(safe_angles)
            else:
                self.frameData[4:20] = copy.deepcopy(self.postureTable[pose])
                self.updateSliders(self.postureTable[pose])
            
            self.originalAngle[0] = 0
            self.indicateEdit()
            # Reset 6-axis values (indices 16-21 in values list)
            if self.is6dof:
                # For Chero-like, values list has 6 elements (0-5), so 6-axis values start at index 6
                for i in range(6):
                    if len(self.values) > 6 + i:  # Check if the index exists
                        self.values[6 + i].set(0)
            else:
                # For other models, 6-axis values start at index 16
                for i in range(6):
                    self.values[16 + i].set(0)
            
            self.composeSend(ports,['i',0])
            self.composeSend(ports, ['k' + pose, 0])
#            if pose == 'rest':
#                self.composeSend(ports, ['d', 0])

    def setStep(self):
        self.frameData[20] = self.getWidget(self.activeFrame, cStep).get()

    def setDelay(self):
        self.frameData[21] = int(self.getWidget(self.activeFrame, cDelay).get())

    def updateSliders(self, angles):
        if self.is6dof:
            # For Chero-like, handle the 6 joints safely
            for i in range(6):
                if i < 2:
                    # Chero-like joints 0,1 → check if angles has enough data
                    if len(angles) > 4 + i:
                        angle_value = angles[4 + i]
                        self.values[i].set(angle_value)
                        self.frameData[4 + i] = angle_value
                    else:
                        # If no data available, set to 0
                        self.values[i].set(0)
                        self.frameData[4 + i] = 0
                else:
                    # Chero-like joints 2,3,4,5 → check if angles has enough data
                    target_idx = 12 + (i - 2)
                    if len(angles) > target_idx:
                        angle_value = angles[target_idx]
                        self.values[i].set(angle_value)
                        self.frameData[target_idx] = angle_value
                    else:
                        # If no data available, set to 0
                        self.values[i].set(0)
                        if len(self.frameData) > target_idx:
                            self.frameData[target_idx] = 0
        else:
            for i in range(16):
                if len(angles) > 4 + i:  # Check if the index exists
                    angle_value = angles[4 + i]
                    self.values[i].set(angle_value)
                    self.frameData[4 + i] = angle_value
                else:
                    # If angle doesn't exist, set to 0
                    self.values[i].set(0)
                    self.frameData[4 + i] = 0
    """
    def keepCheckingPort(self, goodPorts):
        allPorts = Communication.Print_Used_Com()
        while self.keepChecking:
            time.sleep(0.01)
            currentPorts = Communication.Print_Used_Com()
            if set(currentPorts) - set(allPorts):
                newPort = list(set(currentPorts) - set(allPorts))
                time.sleep(0.5)
                checkPortList(goodPorts, newPort)
                self.updatePortMenu()
            elif set(allPorts) - set(currentPorts):
                closedPort = list(set(allPorts) - set(currentPorts))
                inv_dict = {v: k for k, v in goodPorts.items()}
                for p in closedPort:
                    if inv_dict.get(p.split('/')[-1], -1) != -1:
                        printH('Removing', p)
                        goodPorts.pop(inv_dict[p.split('/')[-1]])
                self.updatePortMenu()
            allPorts = copy.deepcopy(currentPorts)
    """
    
    def _start_serial_monitor(self):
        assert_dtr_rts = assertSerialControlLines(normalizeBoardVersion(self.configName, None))
        monitor = threading.Thread(
            target=keepCheckingPort,
            args=(goodPorts, lambda: self.keepChecking, True, self.updatePortMenu),
            kwargs={"probe_new_ports": lambda: not self._ws_ready(), "assert_dtr_rts": assert_dtr_rts},
            daemon=True,
        )
        monitor.start()

    def dial(self, i):
        if self.ready == 1:
            global ports
            global goodPorts
            # buttons = self.frameDial.winfo_children()[2:5]
            key = list(dialTable)[i]
            if key == 'Connect':
                if self.keepChecking:
                    self.composeSend(ports, ['b', [10, 90], 0], 1)
                    closeAllSerial(goodPorts)
                    # self.portMenu.config(state = DISABLED)
                    # self.updatePortMenu()
                    self.keepChecking = False
                    self.buttDialAct(0, False)
                    # for b in buttons:
                    #     b.config(state = DISABLED)
                else:
                    self.dialValue[0].set(True)
                    self.frameDial.winfo_children()[1].update()
                    assert_dtr_rts = assertSerialControlLines(normalizeBoardVersion(self.configName, None))
                    smartConnectPorts(assert_dtr_rts=assert_dtr_rts)
                    self.keepChecking = True
                    self._start_serial_monitor()
                    self.composeSend(ports, ['b', [10, 90], 0])
                    if len(goodPorts) > 0:
                        self.window.after(800, self.sync_ui_from_hardware_model_after_connect)
                # self.frameDial.winfo_children()[1].update()
                self.updatePortMenu()
            elif len(goodPorts) > 0 or self._ws_ready():
                # print("dialState")
                # for j in range(4):
                #     printH(list(dialTable)[j], self.dialValue[j].get())
                # print("end")
                # printH("button name", list(dialTable)[i])
                if key == 'Gyro' and self.boardVer and len(self.boardVer) > 0 and self.boardVer[0] == 'B':
                    # printH("Button state:", self.dialValue[2].get())
                    if self.dialValue[2].get():
                        result = self.composeSend(ports, ['gB', 0])
                        # printH("result", result)
                        if result != -1:  # and result[0][0] == 'G':
                            self.frameDial.winfo_children()[3].config(fg='green')
                        else:
                            self.buttDialAct(2, False)
                    else:
                        result = self.composeSend(ports, ['gb', 0])
                        # printH("result", result)
                        if result != -1:  # and result[0][0] == 'g':
                            self.frameDial.winfo_children()[3].config(fg='red')
                        else:
                            self.buttDialAct(2, True)
                    # printH("gyroFlag", self.dialValue[2].get())
                else:
                    result = self.composeSend(ports, [dialTable[key], 0])
                    if result != -1:
                        state = result[0].replace('\r', '').replace('\n', '')
                        if state == 'k':
                            self.buttDialAct(i, True)
                        elif state == 'P':
                            self.buttDialAct(i, False)
                        elif state == 'g':
                            self.buttDialAct(i, False)
                            # printH("gyroFlag", self.dialValue[2].get())
                        elif state == 'G':
                            self.buttDialAct(i, True)
                            # printH("gyroFlag", self.dialValue[2].get())
                        elif state == 'z':
                            self.buttDialAct(i, False)
                        elif state == 'Z':
                            self.buttDialAct(i, True)

    def on_closing(self):
        if messagebox.askokcancel(txt('Quit'), txt('Do you want to quit?')):
            self.saveConfig(defaultConfPath)
            self.keepChecking = False  # close the background thread for checking serial port
            self._disconnect_websocket()
            self.window.destroy()
            closeAllSerial(goodPorts)
            os._exit(0)
           
if __name__ == '__main__':
    # goodPorts = {}
    try:
#        connectPort(goodPorts)
#        ports = goodPorts
        #        time.sleep(2)
        #        if len(goodPorts)>0:
        #            t=threading.Thread(target=keepReadingSerial,args=(goodPorts,))
        #            t.start()
        model = "Bittle"
        SkillComposer(model, language)
        closeAllSerial(goodPorts)
        os._exit(0)
    except Exception as e:
        logger.info("Exception")
        closeAllSerial(goodPorts)
        raise e

# unused text codes for references
# import string
#        letters = WORDS#string.ascii_lowercase + string.ascii_uppercase + string.digits
#        vNote.set('note: '+ ''.join(random.choice(letters) for i in range(5)) )#'note')
