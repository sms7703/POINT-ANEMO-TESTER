# -*- coding: utf-8 -*-
import serial
import socket
import time
import threading
import functools
import operator
import tkinter as tk
from tkinter import ttk, messagebox
from serial.tools import list_ports
import struct
import subprocess
import sys
import random  # 랜덤 생성을 위한 모듈

# === [자동 업데이트용 표준 라이브러리] ===
import os, json, hashlib, shutil, tempfile, subprocess as sp
import urllib.request

# ---------------------------
# 앱 버전 / 깃허브 설정
# ---------------------------
__VERSION__ = "3.0.4"                 # 버전 업데이트 (F12 변경, 반자동 순차 모드, F1/F2 프리셋 버튼 및 단축키 추가)
GITHUB_OWNER = "sms7703"
GITHUB_REPO  = "POINT-ANEMO-TESTER"
ASSET_NAME_PREFIX = "ANEMO_TESTER_ver"

GITHUB_LATEST_API = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases/latest"
USER_AGENT = "AnemoTester-Updater"

# ---------------------------
# 자동 업데이트 관련 함수들
# ---------------------------
def _parse_version(v: str):
    v = v.strip().lstrip('vV')
    parts = v.split('.')
    return tuple(int(p) for p in parts if p.isdigit())

def _is_newer(remote: str, local: str) -> bool:
    try:
        return _parse_version(remote) > _parse_version(local)
    except:
        return False

def _gh_get_latest_release():
    req = urllib.request.Request(GITHUB_LATEST_API, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=10) as r:
        data = json.loads(r.read().decode("utf-8"))
    tag = data.get("tag_name") or ""
    assets = data.get("assets", [])
    exe_asset = None
    sha_asset = None
    for a in assets:
        name = a.get("name", "")
        if name.lower().endswith(".exe") and name.startswith(ASSET_NAME_PREFIX):
            exe_asset = a
        elif name.lower().endswith(".sha256"):
            sha_asset = a
    return tag, exe_asset, sha_asset

def _download(url: str, outpath: str):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as r, open(outpath, "wb") as f:
        shutil.copyfileobj(r, f)

def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024*1024), b""):
            h.update(chunk)
    return h.hexdigest()

def _read_sha256_from_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            first = f.read().strip().split()
            if first:
                return first[0]
    except:
        pass
    return ""

def check_and_maybe_update(parent_window=None):
    if getattr(sys, 'frozen', False):
        current_exe = os.path.abspath(sys.executable)
    else:
        current_exe = os.path.abspath(sys.argv[0])
    install_dir = os.path.dirname(current_exe)

    try:
        tag, exe_asset, sha_asset = _gh_get_latest_release()
    except Exception as e:
        print("업데이트 체크 실패:", e)
        return

    if not tag or not exe_asset:
        return

    remote_ver = tag
    if not _is_newer(remote_ver, __VERSION__):
        return

    if not messagebox.askyesno(
        "업데이트 확인",
        f"새 버전 {remote_ver}이(가) 있습니다.\n현재 폴더에 새 실행 파일을 설치할까요?\n\n폴더: {install_dir}"
    ):
        return

    tmp_dir = tempfile.mkdtemp(prefix="anemo_dl_")
    tmp_exe_path = os.path.join(tmp_dir, exe_asset["name"])

    try:
        _download(exe_asset["browser_download_url"], tmp_exe_path)
        if sha_asset:
            sha_path = os.path.join(tmp_dir, sha_asset["name"])
            _download(sha_asset["browser_download_url"], sha_path)
            want = _read_sha256_from_text(sha_path).lower()
            got  = _sha256_file(tmp_exe_path).lower()
            if want and want != got:
                messagebox.showerror("업데이트 실패", "무결성 검증 실패(sha256 불일치)")
                return

        final_exe_path = os.path.join(install_dir, exe_asset["name"])
        shutil.copy2(tmp_exe_path, final_exe_path)
        messagebox.showinfo("업데이트 완료", f"새 버전이 설치되었습니다.\n프로그램이 재시작됩니다.")
        try:
            sp.Popen([final_exe_path], cwd=install_dir, close_fds=True)
        except Exception as e:
            messagebox.showerror("업데이트 실패", f"새 버전 실행 오류: {e}")
            return
        
        if parent_window is not None:
            try:
                parent_window.after(100, parent_window.destroy)
            except:
                os._exit(0)
        else:
            os._exit(0)

    except Exception as e:
        messagebox.showerror("업데이트 실패", f"{e}")
        return

# ---------------------------
# 전역 상태 변수
# ---------------------------
current_speed = 0.0
current_direction = 0
is_paused = False

stop_event = threading.Event()
gui_lock = threading.Lock()

# --- 설정 ---
DEFAULT_INTERVAL = 1.0
BAUDRATES = [2400, 4800, 9600, 19200, 38400]

COMM_FORMATS = ["WMT52(NMEA)-PWM2000 단독", "703(BINARY) -390풍속계 판넬", "Blue Sonic"]
MODES = ["시리얼 통신", "랜 통신"]

OP_MODE_WRITE = "쓰기 모드 (Simulator)"
OP_MODE_READ = "읽기 모드 (Monitor/Poller)"
OP_MODES_ALL = [OP_MODE_WRITE, OP_MODE_READ]
OP_MODES_READ_ONLY = [OP_MODE_READ]

# 703 포맷 상수
HEADER_703 = 0x01
LENGTH_703 = 0x06
SCALE_703_DIR = 32767 / 360.0

# ================================
# 데이터 생성 로직
# ================================
def calculate_checksum_nmea(sentence_body):
    checksum = functools.reduce(operator.xor, (ord(c) for c in sentence_body))
    return f"*{checksum:02X}"

def create_nmea_sentence(direction, speed, format_type="WMT52"):
    """
    포맷에 맞게 NMEA 문장을 생성합니다.
    - WMT52: 풍향 정수(000), 풍속 실수(0.0)
    - Blue Sonic: 풍향 실수(000.0), 풍속 실수(000.0) - NMEA 표준 순서 유지
    """
    if "Blue Sonic" in format_type:
        dir_str = f"{float(direction):05.1f}"
        speed_str = f"{float(speed):05.1f}"
        body = f"WIMWV,{dir_str},R,{speed_str},M,A"
    else:
        dir_str = f"{int(direction):03d}"
        speed_str = f"{float(speed):.1f}"
        body = f"WIMWV,{dir_str},R,{speed_str},M,A"
        
    return f"${body}{calculate_checksum_nmea(body)}\r\n"

def create_703_sentence(direction, speed):
    try:
        dir_val = float(direction)
        spd_val = float(speed)
    except:
        dir_val = 0.0
        spd_val = 0.0

    if dir_val < 0.0: dir_val = 0.0
    if dir_val > 359.0: dir_val = 359.0

    direction_scaled = int(round(dir_val * SCALE_703_DIR))
    speed_scaled = int(spd_val * 40)

    data_payload = struct.pack('<BB', HEADER_703, LENGTH_703)
    data_payload += struct.pack('>H', direction_scaled)
    data_payload += struct.pack('>H', speed_scaled)

    xor_sum = 0
    for byte in data_payload:
        xor_sum ^= byte
    checksum = xor_sum ^ 0x33

    final_bytes = data_payload + struct.pack('B', checksum)
    hex_output = " ".join([f"{b:02X}" for b in final_bytes])
    return hex_output, final_bytes

# ================================
# 송신 스레드
# ================================
def sender_thread(comm, app_instance):
    global current_speed, current_direction, is_paused

    last_log_time = 0
    next_tick = time.monotonic()

    while not stop_event.is_set():
        if is_paused:
            stop_event.wait(0.05)
            continue

        try:
            interval = float(app_instance.interval_var.get())
        except:
            interval = DEFAULT_INTERVAL
        if interval < 0.001:
            interval = 0.001

        # 쓰기 모드 서브 동작 처리 (반자동 / 자동)
        if app_instance.op_mode_var.get() == OP_MODE_WRITE:
            sub_mode = app_instance.write_sub_mode_var.get()

            if sub_mode == "SEMI":
                spd_list = app_instance.semi_parsed_speeds
                dir_list = app_instance.semi_parsed_dirs
                hold_list = app_instance.semi_parsed_holds

                if spd_list and dir_list:
                    total_steps = max(len(spd_list), len(dir_list))
                    now_mono = time.monotonic()
                    idx = app_instance.semi_step_index
                    if idx >= total_steps:
                        idx = total_steps - 1
                        app_instance.semi_step_index = idx

                    hold_sec = hold_list[idx % len(hold_list)]
                    elapsed = now_mono - app_instance.semi_step_start_time

                    if not app_instance.semi_finished and elapsed >= hold_sec:
                        if idx + 1 < total_steps:
                            idx += 1
                            app_instance.semi_step_index = idx
                            app_instance.semi_step_start_time = now_mono
                            elapsed = 0.0
                            hold_sec = hold_list[idx % len(hold_list)]
                            step_spd = spd_list[idx % len(spd_list)]
                            step_dir = dir_list[idx % len(dir_list)]
                            app_instance.master.after(
                                0,
                                app_instance.update_gui_log,
                                f">>> [반자동] {idx+1}/{total_steps}단계 전환: 풍속 {step_spd:.1f} m/s, 풍향 {step_dir}°"
                            )
                        else:
                            if app_instance.semi_loop_var.get():
                                idx = 0
                                app_instance.semi_step_index = 0
                                app_instance.semi_step_start_time = now_mono
                                elapsed = 0.0
                                hold_sec = hold_list[0]
                                step_spd = spd_list[0]
                                step_dir = dir_list[0]
                                app_instance.master.after(
                                    0,
                                    app_instance.update_gui_log,
                                    f">>> [반자동] 1/{total_steps}단계 반복 시작: 풍속 {step_spd:.1f} m/s, 풍향 {step_dir}°"
                                )
                            else:
                                app_instance.semi_finished = True

                    cur_step_spd = spd_list[idx % len(spd_list)]
                    cur_step_dir = dir_list[idx % len(dir_list)]
                    current_speed = cur_step_spd
                    current_direction = cur_step_dir

                    if app_instance.semi_finished:
                        msg = f"반자동 완료({total_steps}/{total_steps}): {cur_step_spd:.1f} m/s, {cur_step_dir}° 유지 중"
                    else:
                        remain = max(0.0, hold_sec - elapsed)
                        msg = f"반자동({idx+1}/{total_steps}): {cur_step_spd:.1f} m/s, {cur_step_dir}° (다음까지 {remain:.1f}초)"
                    app_instance.master.after(0, lambda m=msg: app_instance.sim_status_var.set(m))

            elif sub_mode == "AUTO":
                try:
                    # 풍속 랜덤
                    s_min = float(app_instance.rand_spd_min_var.get())
                    s_max = float(app_instance.rand_spd_max_var.get())
                    if s_min > s_max: s_min, s_max = s_max, s_min # swap
                    new_speed = random.uniform(s_min, s_max)
                    
                    # 풍향 랜덤
                    d_min = float(app_instance.rand_dir_min_var.get())
                    d_max = float(app_instance.rand_dir_max_var.get())
                    if d_min > d_max: d_min, d_max = d_max, d_min # swap
                    new_dir = random.uniform(d_min, d_max)

                    # 전역 변수 갱신
                    current_speed = new_speed
                    current_direction = int(new_dir)
                    
                    # UI 표시용 갱신
                    msg = f"자동(랜덤): 풍속 {new_speed:.1f} m/s, 풍향 {int(new_dir)}°"
                    app_instance.master.after(0, lambda m=msg: app_instance.sim_status_var.set(m))

                except Exception as e:
                    # 파싱 에러 시 기존 값 유지
                    pass

        baud_rate = app_instance.baud_var.get()
        if comm['mode'] == "시리얼 통신" and baud_rate == 2400:
            real_interval = max(interval, 0.04)
        else:
            real_interval = interval

        op_mode = app_instance.op_mode_var.get()
        comm_fmt = app_instance.format_var.get()

        data_to_send = None
        msg_display = ""
        tx_status_text = ""

        cur_spd = current_speed
        cur_dir = current_direction

        if op_mode == OP_MODE_WRITE:
            if "703" in comm_fmt:
                if comm['mode'] == "시리얼 통신" and baud_rate != 2400:
                    tx_status_text = "전송 불가: 703 모드는 2400bps 전용입니다."
                    data_to_send = None
                else:
                    hex_str, binary_data = create_703_sentence(cur_dir, cur_spd)
                    tx_status_text = f"송신(703): 풍속:{cur_spd:.1f} 풍향:{cur_dir}°"
                    msg_display = f"HEX: {hex_str}"
                    data_to_send = binary_data
            else:
                tx_status_text = f"송신(NMEA): 풍속:{cur_spd:.1f} 풍향:{cur_dir}°"
                msg_display = create_nmea_sentence(cur_dir, cur_spd, comm_fmt)
                data_to_send = msg_display.encode('ascii')

        elif op_mode == OP_MODE_READ:
            polling_cmd = app_instance.poll_cmd_var.get().strip()
            if "703" in comm_fmt:
                tx_status_text = "송신 데이터: (대기 중 - 수신 모드)"
                data_to_send = None
            elif polling_cmd:
                tx_status_text = f"송신 데이터: {polling_cmd} (Polling...)"
                full_cmd = polling_cmd
                if not full_cmd.endswith('\r') and not full_cmd.endswith('\n'):
                    full_cmd += "\r\n"
                data_to_send = full_cmd.encode('ascii')
                msg_display = full_cmd.strip()
            else:
                data_to_send = None
                tx_status_text = "송신 데이터: (대기 중 - 수신 모드)"

        if data_to_send:
            try:
                if comm['mode'] == "시리얼 통신" and comm.get('ser'):
                    ser = comm['ser']
                    ser.write(data_to_send)
                    if ser.out_waiting and ser.out_waiting > 256:
                        ser.flush()
                    current_time = time.time()
                    if current_time - last_log_time > 0.3:
                        if op_mode == OP_MODE_WRITE:
                            app_instance.master.after(0, app_instance.update_gui_log, f"TX: {msg_display.strip()}")
                        last_log_time = current_time
                    app_instance.master.after(0, app_instance.update_tx_data_ui, tx_status_text)

                elif comm['mode'] == "랜 통신" and comm.get('sock'):
                    comm['sock'].sendall(data_to_send)
                    current_time = time.time()
                    if current_time - last_log_time > 0.3:
                        app_instance.master.after(0, app_instance.update_gui_log, f"TX: {msg_display.strip()}")
                        last_log_time = current_time
                    app_instance.master.after(0, app_instance.update_tx_data_ui, tx_status_text)

            except Exception as e:
                app_instance.master.after(0, app_instance.update_gui_log, f"[TX ERR] {e}")
                if "LAN" in comm['mode'] or "랜" in comm['mode']:
                    stop_event.set()
                    break
        else:
            app_instance.master.after(0, app_instance.update_tx_data_ui, tx_status_text)

        next_tick += real_interval
        now = time.monotonic()
        sleep_for = next_tick - now
        if sleep_for > 0:
            stop_event.wait(sleep_for)
        else:
            next_tick = now

# ================================
# 수신 스레드
# ================================
def receiver_thread(comm, app_instance):
    while not stop_event.is_set():
        if is_paused:
            stop_event.wait(0.05)
            continue

        if app_instance.op_mode_var.get() == OP_MODE_WRITE:
            try:
                if comm['mode'] == "시리얼 통신" and comm.get('ser'):
                    ser = comm['ser']
                    if ser.in_waiting:
                        _ = ser.read(ser.in_waiting)
                elif comm['mode'] == "랜 통신" and comm.get('sock'):
                    sock = comm['sock']
                    sock.settimeout(0.0)
                    try:
                        while True:
                            chunk = sock.recv(4096)
                            if not chunk:
                                break
                    except:
                        pass
                    finally:
                        try:
                            sock.settimeout(0.1)
                        except:
                            pass
            except:
                pass
            stop_event.wait(0.05)
            continue

        try:
            data = b''
            source = ""
            current_fmt = app_instance.format_var.get()

            if comm['mode'] == "시리얼 통신" and comm.get('ser'):
                ser = comm['ser']
                try:
                    if ser.in_waiting:
                        stop_event.wait(0.02)
                        data = ser.read(ser.in_waiting)
                        source = "SER"
                    else:
                        stop_event.wait(0.01)
                except Exception as e:
                    app_instance.master.after(0, app_instance.update_gui_log, f"[SER ERR] {e}")
                    stop_event.wait(0.5)

            elif comm['mode'] == "랜 통신" and comm.get('sock'):
                sock = comm['sock']
                try:
                    chunk = sock.recv(4096)
                    if not chunk:
                        raise ConnectionResetError("Remote closed")
                    data = chunk
                    source = "LAN"
                except socket.timeout:
                    pass
                except Exception as e:
                    app_instance.master.after(0, app_instance.update_gui_log, f"[LAN ERR] {e}")
                    stop_event.set()
                    break

            if data:
                hex_str = ' '.join(f'{b:02X}' for b in data)
                try:
                    text_str = data.decode('ascii', errors='ignore').strip()
                except:
                    text_str = "..."

                is_noise = False
                if "703" not in current_fmt:
                    if not text_str.startswith('$') and "R000" not in text_str:
                        is_noise = True

                if not is_noise:
                    if "703" in current_fmt:
                        log_msg = f"RX({source}): [HEX: {hex_str}]"
                    elif b'R000:' in data:
                        log_msg = f"RX({source}): {text_str}  [HEX: {hex_str}]"
                    else:
                        log_msg = f"RX({source}): {text_str}"
                    app_instance.master.after(0, app_instance.update_gui_log, log_msg)

                parse_result = "해석 불가"

                if "703" in current_fmt:
                    found_703 = False
                    data_len = len(data)
                    for i in range(data_len - 6):
                        if data[i] == HEADER_703 and data[i + 1] == LENGTH_703:
                            packet = data[i:i + 7]
                            received_cs = packet[6]
                            xor_sum = 0
                            for b in packet[:6]:
                                xor_sum ^= b
                            calc_cs = xor_sum ^ 0x33
                            if received_cs == calc_cs:
                                try:
                                    dir_raw = struct.unpack('>H', packet[2:4])[0]
                                    spd_raw = struct.unpack('>H', packet[4:6])[0]

                                    spd = spd_raw / 40.0
                                    ang = dir_raw / SCALE_703_DIR
                                    if ang < 0.0: ang = 0.0
                                    elif ang > 359.0: ang = 359.0

                                    parse_result = f"수신(703): 풍속: {spd:.1f} m/s, 풍향: {ang:.1f}°"
                                    found_703 = True
                                    break
                                except:
                                    pass
                    if not found_703 and len(data) >= 2 and data[0] == HEADER_703 and data[1] == LENGTH_703:
                        parse_result = "703 헤더 감지됨 (체크섬/길이 부족)"

                else:
                    if b"$WIMWV" in data:
                        try:
                            lines = text_str.splitlines()
                            for line in lines:
                                if "WIMWV" in line:
                                    parts = line.split(',')
                                    if len(parts) >= 5:
                                        val1 = float(parts[1]) if parts[1] else 0.0
                                        val3 = float(parts[3]) if parts[3] else 0.0
                                        
                                        # NMEA 표준 (WMT52, Blue Sonic 동일): 첫번째 데이터는 풍향, 세번째는 풍속
                                        ang, spd = val1, val3
                                        
                                        parse_result = f"수신(NMEA): 풍속: {spd:.1f} m/s, 풍향: {ang:.1f}°"
                                        break
                        except:
                            parse_result = "NMEA 파싱 오류"
                    elif b'R000:' in data:
                        try:
                            start_idx = data.find(b'R000:')
                            if start_idx != -1 and len(data) >= start_idx + 13:
                                payload = data[start_idx + 5: start_idx + 13]
                                val1, val2 = struct.unpack('<ff', payload)
                                parse_result = f"수신(R000): 풍속: {val2:.1f} m/s, 풍향: {val1:.1f}°"
                            else:
                                parse_result = "R000 데이터 길이 부족"
                        except Exception as e:
                            parse_result = f"R000 파싱 오류: {e}"

                if parse_result != "해석 불가":
                    if app_instance.op_mode_var.get() == OP_MODE_READ:
                        app_instance.master.after(0, app_instance.update_parsed_data, parse_result)

        except Exception as e:
            if not stop_event.is_set():
                print(f"Recv Error: {e}")
            time.sleep(1)

# ================================
# GUI Application
# ================================
class AnemometerTesterApp:
    def __init__(self, master):
        self.master = master
        self.master.title(f"풍향풍속계 통합테스터 민쑤 ver {__VERSION__}")

        self.master.protocol("WM_DELETE_WINDOW", self.on_closing)
        self.master.geometry("800x800")
        self.master.resizable(True, True)

        self.comm = {'mode': MODES[0], 'ser': None, 'sock': None}
        self.sender_thread = None
        self.receiver_thread = None

        self.op_mode_var = tk.StringVar(value=OP_MODE_WRITE)
        self.mode_var = tk.StringVar(value=MODES[0])
        self.format_var = tk.StringVar(value=COMM_FORMATS[0])
        self.port_var = tk.StringVar()
        self.baud_var = tk.IntVar(value=4800)
        self.ip_var = tk.StringVar(value="192.168.0.2")
        self.lan_port_var = tk.IntVar(value=4000)
        self.interval_var = tk.StringVar(value="1.0")
        self.poll_cmd_var = tk.StringVar(value="R000?")
        
        self.speed_var = tk.StringVar(value="0.0")
        self.direction_var = tk.StringVar(value="0")

        self.write_sub_mode_var = tk.StringVar(value="MANUAL")

        # 반자동(순차) 설정 변수 (풍향은 0 ~ 359 양 끝값 기본 지정)
        self.semi_spd_seq_var = tk.StringVar(value="0, 16, 20")
        self.semi_dir_seq_var = tk.StringVar(value="0, 359")
        self.semi_hold_var = tk.StringVar(value="5")
        self.semi_loop_var = tk.BooleanVar(value=False)
        self.semi_parsed_speeds = [0.0, 16.0, 20.0]
        self.semi_parsed_dirs = [0, 359]
        self.semi_parsed_holds = [5.0]
        self.semi_step_index = 0
        self.semi_step_start_time = time.monotonic()
        self.semi_finished = False
        self.pause_started_at = None

        # 자동(랜덤) 설정 변수
        self.rand_spd_min_var = tk.StringVar(value="0.0")
        self.rand_spd_max_var = tk.StringVar(value="30.0")
        self.rand_dir_min_var = tk.StringVar(value="0")
        self.rand_dir_max_var = tk.StringVar(value="359")

        self.my_local_ip_var = tk.StringVar(value="확인 중...")
        self.sim_status_var = tk.StringVar(value="현재 송신 설정값: 설정 필요")
        self.status_var = tk.StringVar(value="대기 중")
        self.rx_display_var = tk.StringVar(value="수신 데이터: 대기 중...")
        self.tx_display_var = tk.StringVar(value="송신 데이터: 대기 중...")

        self.patch_win = None
        self.patch_note_text = (
            "=== 패치노트 ===\n"
            f"최종버전: v{__VERSION__} (2026-12-03)\n\n"
            "[v3.0.4] (2026-12-03)\n"
            "- 반자동(순차) 단계별 n초 유지 모드 추가 (선택 시 반복·1단계 자동 적용)\n"
            "- 선택1(F1)/선택2(F2) 프리셋 및 사용법(F12) 변경\n"
            "- 데이터 포맷 명칭 변경 (PWM2000 / 390 판넬)\n\n"
            "[v3.0.3]\n"
            "- 랜(LAN) 통신 쓰기 모드(Simulator) 지원 추가\n\n"
            "[v3.0.2] (2026-03-19)\n"
            "- GitHub 자동 업데이트 / 703 스케일(32767/360) 유지\n"
            "- 쓰기 모드 자동(Random) 생성 기능 추가\n"
            "- Blue Sonic 풍향/풍속 역전 버그 수정\n"
        )

        self.help_win = None
        self.usage_text = (
            "=== 사용법 ===\n"
            "1) 통신 선택\n"
            "   - 시리얼 통신: PC ↔ 390\n"
            "     · 703(Binary): Baud 2400 필수\n"
            "     · WMT52(NMEA): Baud 4800 필수\n"
            "   - 랜 통신: PWM-2000(WMT52 등) 송수신 지원\n"
            "\n"
            "2) 동작 모드\n"
            "   - 쓰기: 시뮬레이션 데이터 송신\n"
            "     [수동] 원하는 값 고정 전송 및 선택1/선택2 버튼\n"
            "     [반자동] 쉼표(,)로 지정한 풍속/풍향(0~359) 순서대로 n초 유지 후 전환\n"
            "     [자동] 설정한 범위 내 랜덤 전송\n"
            "   - 읽기: 센서 수신 / 필요 시 폴링 명령\n"
            "\n"
            "3) 단축키 / 빠른 선택\n"
            "   - 선택 1 (F1) : 풍속 0.0 m/s, 풍향 0° 즉시 적용\n"
            "   - 선택 2 (F2) : 풍속 70.0 m/s, 풍향 359° 즉시 적용\n"
            "   - F12          : 사용법 열기\n"
        )

        self.create_ui()
        self.update_port_list()
        self.check_my_ip()
        self.master.after(10, self.on_mode_change)

        self.master.bind("<F1>", lambda e: self.set_quick_preset(0.0, 0, "F1"))
        self.master.bind("<F2>", lambda e: self.set_quick_preset(70.0, 359, "F2"))
        self.master.bind("<F12>", lambda e: self.open_usage_help())
        self.master.after(1500, lambda: check_and_maybe_update(self.master))

    def set_quick_preset(self, speed_val, dir_val, key_label):
        global current_speed, current_direction
        if self.op_mode_var.get() != OP_MODE_WRITE:
            if str(self.btn_connect.cget("state")) == "normal":
                self.op_mode_var.set(OP_MODE_WRITE)
                self.on_op_mode_change()
            else:
                self.update_gui_log(f"[{key_label}] 쓰기 모드에서만 프리셋 값이 송신됩니다.")
                return

        if self.write_sub_mode_var.get() != "MANUAL":
            self.write_sub_mode_var.set("MANUAL")
            self.toggle_write_ui()

        s_val = float(speed_val)
        d_int = int(dir_val)
        self.speed_var.set(f"{s_val:.1f}")
        self.direction_var.set(str(d_int))

        current_speed = s_val
        current_direction = d_int

        self.sim_status_var.set(f"[{key_label}] 수동 고정: 풍속 {s_val:.1f} m/s, 풍향 {d_int}°")
        self.update_gui_log(f">>> [{key_label} 프리셋] 풍속:{s_val:.1f} m/s, 풍향:{d_int}° 적용")

    def check_my_ip(self):
        try:
            hostname = socket.gethostname()
            all_ips = socket.gethostbyname_ex(hostname)[2]
            valid_ips = [ip for ip in all_ips if not ip.startswith("127.")]
            if valid_ips:
                self.my_local_ip_var.set(" / ".join(valid_ips))
            else:
                self.my_local_ip_var.set("IP 찾기 실패 (네트워크 확인)")
        except Exception:
            self.my_local_ip_var.set("확인 불가")

    def open_system_settings(self):
        mode = self.mode_var.get()
        try:
            if 'win' in sys.platform:
                if "랜 통신" in mode:
                    subprocess.Popen('ncpa.cpl', shell=True)
                else:
                    subprocess.Popen('devmgmt.msc', shell=True)
            else:
                messagebox.showinfo("정보", "이 기능은 Windows 환경에서만 작동합니다.")
        except Exception as e:
            messagebox.showerror("오류", f"설정 창을 열 수 없습니다: {e}")

    def open_patch_note(self):
        if self.patch_win is not None and self.patch_win.winfo_exists():
            self.patch_win.lift()
            return
        self.patch_win = tk.Toplevel(self.master)
        self.patch_win.title("Patch Note")
        self.patch_win.geometry("360x320")
        self.patch_win.resizable(False, False)
        ttk.Label(self.patch_win, text="Patch Note", font=("Malgun Gothic", 11, "bold")).pack(anchor="center", pady=(10, 5))
        text_widget = tk.Text(self.patch_win, height=17, width=44, wrap="word")
        text_widget.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))
        text_widget.insert("1.0", self.patch_note_text)
        text_widget.config(state="disabled")

    def open_usage_help(self):
        if self.help_win is not None and self.help_win.winfo_exists():
            self.help_win.lift()
            return
        self.help_win = tk.Toplevel(self.master)
        self.help_win.title("사용법")
        self.help_win.geometry("380x380")
        self.help_win.resizable(False, False)
        ttk.Label(self.help_win, text="사용법 (F12)", font=("Malgun Gothic", 11, "bold")).pack(anchor="center", pady=(10, 5))
        text_widget = tk.Text(self.help_win, height=19, width=48, wrap="word")
        text_widget.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))
        text_widget.insert("1.0", self.usage_text)
        text_widget.config(state="disabled")

    def create_ui(self):
        main_frame = ttk.Frame(self.master, padding=10)
        main_frame.pack(fill=tk.BOTH, expand=True)
        main_frame.columnconfigure(0, weight=1)
        main_frame.columnconfigure(1, weight=1)
        main_frame.rowconfigure(2, weight=1)

        self.btn_help = ttk.Button(self.master, text="사용법(F12)", width=11, command=self.open_usage_help)
        self.btn_help.place(relx=1.0, x=-100, y=10, anchor="ne")
        self.btn_patch = ttk.Button(self.master, text="패치노트", width=8, command=self.open_patch_note)
        self.btn_patch.place(relx=1.0, x=-10, y=10, anchor="ne")

        info_frame = ttk.LabelFrame(main_frame, text="실시간 데이터 상태", padding=10)
        info_frame.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        self.lbl_rx = ttk.Label(info_frame, textvariable=self.rx_display_var, font=("Malgun Gothic", 16, "bold"), foreground="blue")
        self.lbl_rx.pack(anchor="center", pady=2)
        self.lbl_tx = ttk.Label(info_frame, textvariable=self.tx_display_var, font=("Malgun Gothic", 16, "bold"), foreground="red")
        self.lbl_tx.pack(anchor="center", pady=2)

        conn_frame = ttk.LabelFrame(main_frame, text="1. 통신 연결 설정", padding=10)
        conn_frame.grid(row=1, column=0, padx=5, sticky="nsew")
        conn_frame.columnconfigure(0, weight=1)

        mode_select_frame = ttk.Frame(conn_frame)
        mode_select_frame.grid(row=0, column=0, columnspan=2, sticky="ew", pady=5)
        mode_select_frame.columnconfigure(1, weight=1)
        ttk.Label(mode_select_frame, text="통신 방식:").grid(row=0, column=0, sticky="w")
        self.mode_combo = ttk.Combobox(mode_select_frame, textvariable=self.mode_var, values=MODES, state="readonly")
        self.mode_combo.grid(row=0, column=1, sticky="ew", padx=(5, 0))
        self.mode_combo.bind("<<ComboboxSelected>>", lambda e: self.on_mode_change())

        self.settings_container = ttk.Frame(conn_frame)
        self.settings_container.grid(row=1, column=0, columnspan=2, sticky="ew", pady=5)
        self.settings_container.columnconfigure(0, weight=1)

        self.serial_frame = ttk.Frame(self.settings_container)
        self.serial_frame.grid(row=0, column=0, sticky="nsew")
        self.serial_frame.columnconfigure(1, weight=1)
        ttk.Label(self.serial_frame, text="Port:").grid(row=0, column=0, sticky="w")
        self.port_combo = ttk.Combobox(self.serial_frame, textvariable=self.port_var, width=8)
        self.port_combo.grid(row=0, column=1, sticky="ew", padx=(5, 5))
        self.btn_refresh = ttk.Button(self.serial_frame, text="새로고침", command=self.update_port_list, width=10)
        self.btn_refresh.grid(row=0, column=2, sticky="w", padx=(0, 10))
        ttk.Label(self.serial_frame, text="Baud:").grid(row=0, column=3, sticky="w")
        self.baud_combo = ttk.Combobox(self.serial_frame, textvariable=self.baud_var, values=BAUDRATES, width=7, state="readonly")
        self.baud_combo.grid(row=0, column=4, sticky="w")

        self.lan_frame = ttk.Frame(self.settings_container)
        self.lan_frame.grid(row=0, column=0, sticky="nsew")
        self.lan_frame.columnconfigure(1, weight=1)
        ttk.Label(self.lan_frame, text="타겟 IP:").grid(row=0, column=0, sticky="w")
        ttk.Entry(self.lan_frame, textvariable=self.ip_var).grid(row=0, column=1, sticky="ew", padx=(5, 10))
        ttk.Label(self.lan_frame, text="Port:").grid(row=0, column=2, sticky="w")
        ttk.Entry(self.lan_frame, textvariable=self.lan_port_var, width=5).grid(row=0, column=3, sticky="w")
        ttk.Label(self.lan_frame, text="내 PC IP:").grid(row=1, column=0, sticky="w", pady=(5, 0))
        ttk.Label(self.lan_frame, textvariable=self.my_local_ip_var, foreground="blue").grid(row=1, column=1, columnspan=3, sticky="w", pady=(5, 0), padx=5)

        self.btn_system_settings = ttk.Button(conn_frame, text="장치 관리자", command=self.open_system_settings)
        self.btn_system_settings.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(5, 0))

        self.btn_connect = ttk.Button(conn_frame, text="연결 하기", command=self.connect)
        self.btn_connect.grid(row=3, column=0, columnspan=2, pady=(10, 5), sticky="ew")

        self.btn_disconnect = ttk.Button(conn_frame, text="연결 종료", command=self.disconnect, state=tk.DISABLED)
        self.btn_disconnect.grid(row=4, column=0, columnspan=2, sticky="ew")

        op_frame = ttk.LabelFrame(main_frame, text="2. 동작 모드 설정", padding=10)
        op_frame.grid(row=1, column=1, padx=5, sticky="nsew")
        op_frame.columnconfigure(1, weight=1)

        ttk.Label(op_frame, text="동작 모드:").grid(row=0, column=0, sticky="w", pady=5)
        self.op_mode_combo = ttk.Combobox(op_frame, textvariable=self.op_mode_var, values=OP_MODES_ALL, state="readonly")
        self.op_mode_combo.grid(row=0, column=1, sticky="ew", pady=5, padx=5)
        self.op_mode_combo.bind("<<ComboboxSelected>>", lambda e: self.on_op_mode_change())

        ttk.Label(op_frame, text="데이터 포맷:").grid(row=1, column=0, sticky="w", pady=5)
        self.format_combo = ttk.Combobox(op_frame, textvariable=self.format_var, values=COMM_FORMATS, state="readonly")
        self.format_combo.grid(row=1, column=1, sticky="ew", pady=5, padx=5)

        ttk.Label(op_frame, text="전송 주기(초):").grid(row=2, column=0, sticky="w", pady=5)
        ttk.Entry(op_frame, textvariable=self.interval_var, width=10).grid(row=2, column=1, sticky="w", pady=5, padx=5)

        self.detail_frame = ttk.Frame(op_frame, height=175)
        self.detail_frame.grid(row=3, column=0, columnspan=2, pady=5, sticky="ew")
        self.detail_frame.grid_propagate(False)
        self.detail_frame.columnconfigure(0, weight=1)

        self.write_widgets_frame = ttk.Frame(self.detail_frame)
        self.write_widgets_frame.grid(row=0, column=0, sticky="nsew")
        self.write_widgets_frame.columnconfigure(0, weight=1)
        
        rb_frame = ttk.Frame(self.write_widgets_frame)
        rb_frame.pack(fill=tk.X, pady=(0, 4))
        ttk.Radiobutton(rb_frame, text="수동(고정값)", variable=self.write_sub_mode_var, value="MANUAL", command=self.toggle_write_ui).pack(side=tk.LEFT, padx=4)
        ttk.Radiobutton(rb_frame, text="반자동(순차)", variable=self.write_sub_mode_var, value="SEMI", command=self.toggle_write_ui).pack(side=tk.LEFT, padx=4)
        ttk.Radiobutton(rb_frame, text="자동(랜덤범위)", variable=self.write_sub_mode_var, value="AUTO", command=self.toggle_write_ui).pack(side=tk.LEFT, padx=4)

        # 1) 수동(고정값) 패널
        self.w_manual_frame = ttk.Frame(self.write_widgets_frame)
        self.w_manual_frame.columnconfigure(1, weight=1)
        self.w_manual_frame.columnconfigure(3, weight=1)
        
        ttk.Label(self.w_manual_frame, text="풍속:").grid(row=0, column=0, sticky="w")
        self.ent_manual_spd = ttk.Entry(self.w_manual_frame, textvariable=self.speed_var, width=5)
        self.ent_manual_spd.grid(row=0, column=1, sticky="ew", padx=(5, 5))
        
        ttk.Label(self.w_manual_frame, text="풍향:").grid(row=0, column=2, sticky="w")
        self.ent_manual_dir = ttk.Entry(self.w_manual_frame, textvariable=self.direction_var, width=5)
        self.ent_manual_dir.grid(row=0, column=3, sticky="ew", padx=(5, 5))
        
        self.btn_manual_apply = ttk.Button(self.w_manual_frame, text="적용", width=5, command=self.apply_values)
        self.btn_manual_apply.grid(row=0, column=4, sticky="e")

        self.btn_preset_1 = ttk.Button(
            self.w_manual_frame,
            text="선택 1 : 풍속 0 / 풍향 0 (F1)",
            command=lambda: self.set_quick_preset(0.0, 0, "F1")
        )
        self.btn_preset_1.grid(row=1, column=0, columnspan=5, sticky="ew", pady=(5, 2))

        self.btn_preset_2 = ttk.Button(
            self.w_manual_frame,
            text="선택 2 : 풍속 70 / 풍향 359 (F2)",
            command=lambda: self.set_quick_preset(70.0, 359, "F2")
        )
        self.btn_preset_2.grid(row=2, column=0, columnspan=5, sticky="ew", pady=(2, 0))

        # 2) 반자동(순차) 패널
        self.w_semi_frame = ttk.Frame(self.write_widgets_frame)
        s_row1 = ttk.Frame(self.w_semi_frame)
        s_row1.pack(fill=tk.X, pady=1)
        ttk.Label(s_row1, text="풍속 순서:", width=9).pack(side=tk.LEFT)
        ttk.Entry(s_row1, textvariable=self.semi_spd_seq_var, width=18).pack(side=tk.LEFT, padx=2, fill=tk.X, expand=True)
        ttk.Label(s_row1, text="m/s", width=4).pack(side=tk.LEFT, padx=(2, 0))

        s_row2 = ttk.Frame(self.w_semi_frame)
        s_row2.pack(fill=tk.X, pady=1)
        ttk.Label(s_row2, text="풍향 순서:", width=9).pack(side=tk.LEFT)
        ttk.Entry(s_row2, textvariable=self.semi_dir_seq_var, width=18).pack(side=tk.LEFT, padx=2, fill=tk.X, expand=True)
        ttk.Label(s_row2, text="deg", width=4).pack(side=tk.LEFT, padx=(2, 0))

        s_row3 = ttk.Frame(self.w_semi_frame)
        s_row3.pack(fill=tk.X, pady=1)
        ttk.Label(s_row3, text="유지(초):", width=9).pack(side=tk.LEFT)
        ttk.Entry(s_row3, textvariable=self.semi_hold_var, width=6).pack(side=tk.LEFT, padx=2)
        ttk.Checkbutton(s_row3, text="반복", variable=self.semi_loop_var).pack(side=tk.LEFT, padx=(6, 6))
        ttk.Button(s_row3, text="적용(1단계부터)", command=self.apply_semi_values).pack(side=tk.LEFT)

        # 3) 자동(랜덤범위) 패널
        self.w_auto_frame = ttk.Frame(self.write_widgets_frame)
        
        row1 = ttk.Frame(self.w_auto_frame)
        row1.pack(fill=tk.X, pady=2)
        ttk.Label(row1, text="풍속 범위:", width=9).pack(side=tk.LEFT)
        self.ent_spd_min = ttk.Entry(row1, textvariable=self.rand_spd_min_var, width=5)
        self.ent_spd_min.pack(side=tk.LEFT, padx=2)
        ttk.Label(row1, text="~").pack(side=tk.LEFT)
        self.ent_spd_max = ttk.Entry(row1, textvariable=self.rand_spd_max_var, width=5)
        self.ent_spd_max.pack(side=tk.LEFT, padx=2)
        ttk.Label(row1, text="m/s").pack(side=tk.LEFT)

        row2 = ttk.Frame(self.w_auto_frame)
        row2.pack(fill=tk.X, pady=2)
        ttk.Label(row2, text="풍향 범위:", width=9).pack(side=tk.LEFT)
        self.ent_dir_min = ttk.Entry(row2, textvariable=self.rand_dir_min_var, width=5)
        self.ent_dir_min.pack(side=tk.LEFT, padx=2)
        ttk.Label(row2, text="~").pack(side=tk.LEFT)
        self.ent_dir_max = ttk.Entry(row2, textvariable=self.rand_dir_max_var, width=5)
        self.ent_dir_max.pack(side=tk.LEFT, padx=2)
        ttk.Label(row2, text="deg").pack(side=tk.LEFT)

        self.lbl_sim_status = ttk.Label(self.write_widgets_frame, textvariable=self.sim_status_var, foreground="gray", font=("Malgun Gothic", 9))
        self.lbl_sim_status.pack(anchor="c", pady=(4, 0))

        self.read_widgets_frame = ttk.Frame(self.detail_frame)
        self.read_widgets_frame.grid(row=0, column=0, sticky="nsew")
        self.read_widgets_frame.columnconfigure(0, weight=1)
        ttk.Label(self.read_widgets_frame, text="[폴링 명령어 (비워두면 수신 전용)]", foreground="green").grid(row=0, column=0, sticky="w")
        ttk.Entry(self.read_widgets_frame, textvariable=self.poll_cmd_var).grid(row=1, column=0, sticky="ew", pady=(0, 5))
        ttk.Label(self.read_widgets_frame, text="* 자동 전송 센서는 위 칸을 비우세요.", foreground="gray", font=("Malgun Gothic", 8)).grid(row=2, column=0, sticky="w")
        ttk.Label(self.read_widgets_frame, text="* 703읽기모드는 WMT32포맷 4800속도 해야함", foreground="red", font=("Malgun Gothic", 8)).grid(row=3, column=0, sticky="w")

        self.btn_pause = ttk.Button(op_frame, text="일시 정지", command=self.toggle_pause, state=tk.DISABLED)
        self.btn_pause.grid(row=4, column=0, columnspan=2, sticky="ew", pady=5)

        log_frame = ttk.LabelFrame(main_frame, text="3. RAW 로그", padding=5)
        log_frame.grid(row=2, column=0, columnspan=2, sticky="nsew", pady=5)
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)
        self.log_text = tk.Text(log_frame, height=8, font=("Consolas", 9))
        scr = ttk.Scrollbar(log_frame, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scr.set)
        self.log_text.grid(row=0, column=0, sticky="nsew")
        scr.grid(row=0, column=1, sticky="ns")
        ttk.Button(log_frame, text="로그 지우기", command=lambda: self.log_text.delete(1.0, tk.END)).grid(row=1, column=0, sticky="e")

        self.lbl_status = ttk.Label(self.master, textvariable=self.status_var, relief=tk.SUNKEN, anchor="w")
        self.lbl_status.pack(side=tk.BOTTOM, fill=tk.X)
        
        self.toggle_write_ui()

    def toggle_write_ui(self):
        mode = self.write_sub_mode_var.get()
        self.w_manual_frame.pack_forget()
        self.w_semi_frame.pack_forget()
        self.w_auto_frame.pack_forget()

        if mode == "MANUAL":
            self.w_manual_frame.pack(fill=tk.X, pady=2, before=self.lbl_sim_status)
            self.apply_values()
        elif mode == "SEMI":
            self.w_semi_frame.pack(fill=tk.X, pady=2, before=self.lbl_sim_status)
            self.semi_loop_var.set(True)           # <--- [수정] 반자동(순차) 클릭 시 '반복' 자동 체크
            self.apply_semi_values(log_output=True)  # <--- [수정] '적용(1단계부터)' 클릭과 동일하게 1단계부터 즉시 적용
        else:  # AUTO
            self.w_auto_frame.pack(fill=tk.X, pady=2, before=self.lbl_sim_status)
            self.sim_status_var.set("자동 모드: 설정된 범위 내 랜덤 전송 중...")

    def apply_semi_values(self, log_output=True):
        global current_speed, current_direction
        try:
            raw_spds = [x.strip() for x in self.semi_spd_seq_var.get().split(",") if x.strip()]
            if not raw_spds:
                if log_output:
                    messagebox.showwarning("입력 오류", "풍속 순서를 1개 이상 입력하세요. (예: 0, 16, 20)")
                return
            spd_list = []
            for item in raw_spds:
                val = float(item)
                if not (0 <= val <= 99):
                    if log_output:
                        messagebox.showwarning("범위 초과", "풍속은 0 ~ 99 범위로 입력하세요.")
                    return
                spd_list.append(val)

            raw_dirs = [x.strip() for x in self.semi_dir_seq_var.get().split(",") if x.strip()]
            dir_list = []
            if not raw_dirs:
                dir_list = [0]
            else:
                for item in raw_dirs:
                    d_int = int(float(item))
                    if not (0 <= d_int <= 359):
                        if log_output:
                            messagebox.showwarning("범위 초과", "풍향은 0 ~ 359 범위로 입력하세요. (끝값: 0, 359)")
                        return
                    dir_list.append(d_int)

            raw_holds = [x.strip() for x in self.semi_hold_var.get().split(",") if x.strip()]
            hold_list = []
            if not raw_holds:
                hold_list = [5.0]
            else:
                for item in raw_holds:
                    h_val = float(item)
                    if h_val <= 0:
                        if log_output:
                            messagebox.showwarning("범위 초과", "유지 시간(초)은 0보다 커야 합니다.")
                        return
                    hold_list.append(h_val)

            self.semi_parsed_speeds = spd_list
            self.semi_parsed_dirs = dir_list
            self.semi_parsed_holds = hold_list
            self.semi_step_index = 0
            self.semi_step_start_time = time.monotonic()
            self.semi_finished = False

            current_speed = spd_list[0]
            current_direction = dir_list[0]

            total_steps = max(len(spd_list), len(dir_list))
            self.sim_status_var.set(
                f"반자동(1/{total_steps}): {spd_list[0]:.1f} m/s, {dir_list[0]}° ({hold_list[0]:.1f}초 유지)"
            )
            if log_output:
                self.update_gui_log(
                    f">>> 반자동 설정 적용: 풍속={spd_list}, 풍향={dir_list}, 유지={hold_list}초"
                )
        except ValueError:
            if log_output:
                messagebox.showerror("입력 오류", "풍속/풍향/유지시간은 쉼표(,)로 구분된 숫자로 입력하세요.")

    def update_port_list(self):
        ports = list_ports.comports()
        self.port_combo['values'] = [p.device for p in ports]
        if ports:
            self.port_var.set(ports[0].device)

    def on_mode_change(self):
        mode = self.mode_var.get()
        if "랜 통신" in mode:
            self.lan_frame.tkraise()
            self.btn_system_settings.config(state=tk.NORMAL, text="네트워크 설정")
            self.check_my_ip()
            self.op_mode_combo.config(state="readonly")
            self.op_mode_combo.config(values=OP_MODES_ALL)
        else:
            self.serial_frame.tkraise()
            self.btn_system_settings.config(state=tk.NORMAL, text="장치 관리자")
            self.op_mode_combo.config(state="readonly")
            self.op_mode_combo.config(values=OP_MODES_ALL)
        self.on_op_mode_change()

    def on_op_mode_change(self):
        mode = self.op_mode_var.get()
        if mode == OP_MODE_WRITE:
            self.read_widgets_frame.grid_remove()
            self.write_widgets_frame.grid()
            self.format_combo.config(state="readonly")
            self.rx_display_var.set("수신 데이터: 대기 중... (송신 전용)")
        else:
            self.write_widgets_frame.grid_remove()
            self.read_widgets_frame.grid()
            self.format_combo.config(state="readonly")
            self.tx_display_var.set("송신 데이터: 대기 중... (수신 전용)")

    def apply_values(self):
        global current_speed, current_direction
        if self.write_sub_mode_var.get() != "MANUAL":
            return
        try:
            s_val = float(self.speed_var.get())
            d_val = float(self.direction_var.get())
            d_int = int(d_val)

            if not (0 <= s_val <= 99):
                messagebox.showwarning("범위 초과", "풍속(0 ~ 99)")
                return
            if not (0 <= d_int <= 359):
                messagebox.showwarning("범위 초과", "풍향(0 ~ 359)")
                return

            current_speed = s_val
            current_direction = d_int

            self.sim_status_var.set(f"수동 고정: 풍속 {s_val} m/s, 풍향 {d_int}°")
            self.update_gui_log(f">>> 수동 값 변경: 풍속:{s_val}, 풍향:{d_int}")

        except ValueError:
            messagebox.showerror("입력 오류", "유효한 숫자를 입력하세요.")

    def toggle_pause(self):
        global is_paused
        is_paused = not is_paused
        paused_now = is_paused
        self.btn_pause.config(text="전송 재개" if is_paused else "일시 정지")
        msg_time = time.strftime('%H:%M:%S')
        if paused_now:
            self.pause_started_at = time.monotonic()
            self.update_gui_log(f"!!! 사용자 일시 정지 ({msg_time}) !!!")
        else:
            if self.pause_started_at is not None:
                self.semi_step_start_time += (time.monotonic() - self.pause_started_at)
                self.pause_started_at = None
            self.update_gui_log(f"!!! 동작 재개 ({msg_time}) !!!")

    def update_gui_log(self, msg):
        self.log_text.insert(tk.END, f"[{time.strftime('%H:%M:%S')}] {msg}\n")
        self.log_text.see(tk.END)

    def update_parsed_data(self, msg):
        self.rx_display_var.set(msg)

    def update_tx_data_ui(self, msg):
        self.tx_display_var.set(msg)

    def connect(self):
        global stop_event, is_paused
        stop_event.clear()
        is_paused = False
        self.pause_started_at = None
        self.btn_pause.config(text="일시 정지")

        if self.op_mode_var.get() == OP_MODE_WRITE and self.write_sub_mode_var.get() == "SEMI":
            self.apply_semi_values(log_output=False)

        mode = self.mode_var.get()
        self.comm['mode'] = mode

        try:
            if "시리얼 통신" in mode:
                port = self.port_var.get()
                baud = self.baud_var.get()

                self.comm['ser'] = serial.Serial(
                    port=port,
                    baudrate=baud,
                    bytesize=serial.EIGHTBITS,
                    parity=serial.PARITY_NONE,
                    stopbits=serial.STOPBITS_ONE,
                    timeout=0.0,
                    write_timeout=0.05,
                    rtscts=False,
                    dsrdtr=False,
                    xonxoff=False,
                )
                try:
                    self.comm['ser'].reset_input_buffer()
                    self.comm['ser'].reset_output_buffer()
                except:
                    pass
                self.status_var.set(f"연결됨: {port} ({baud}bps)")
            else:
                ip = self.ip_var.get()
                port = int(self.lan_port_var.get())
                self.update_gui_log(f"LAN 연결 중... {ip}:{port}")
                sock = socket.create_connection((ip, port), timeout=3.0)
                sock.settimeout(0.1)
                self.comm['sock'] = sock
                self.status_var.set(f"연결됨: {ip}:{port}")

            self.sender_thread = threading.Thread(target=sender_thread, args=(self.comm, self), daemon=True)
            self.receiver_thread = threading.Thread(target=receiver_thread, args=(self.comm, self), daemon=True)
            self.sender_thread.start()
            self.receiver_thread.start()

            self.btn_connect.config(state=tk.DISABLED)
            self.btn_disconnect.config(state=tk.NORMAL)
            self.btn_pause.config(state=tk.NORMAL)

            if "시리얼" in mode:
                self.btn_refresh.config(state=tk.DISABLED)
                self.port_combo.config(state="disabled")
                self.baud_combo.config(state="disabled")

            self.mode_combo.config(state="disabled")
            self.op_mode_combo.config(state="disabled")

        except Exception as e:
            messagebox.showerror("연결 실패", str(e))
            self.status_var.set("연결 실패")

    def disconnect(self):
        global is_paused
        stop_event.set()
        time.sleep(0.1)

        if self.comm['ser']:
            try:
                self.comm['ser'].close()
            except:
                pass
            self.comm['ser'] = None
        if self.comm['sock']:
            try:
                self.comm['sock'].shutdown(socket.SHUT_RDWR)
                self.comm['sock'].close()
            except:
                pass
            self.comm['sock'] = None

        self.btn_connect.config(state=tk.NORMAL)
        self.btn_disconnect.config(state=tk.DISABLED)
        self.btn_pause.config(state=tk.DISABLED)
        self.btn_refresh.config(state=tk.NORMAL)
        self.port_combo.config(state="normal")
        self.baud_combo.config(state="readonly")
        self.mode_combo.config(state="readonly")
        self.op_mode_combo.config(state="readonly", values=OP_MODES_ALL)

        is_paused = False
        self.pause_started_at = None
        self.btn_pause.config(text="일시 정지")

        self.status_var.set("연결 종료")
        self.update_gui_log("연결 종료")
        self.tx_display_var.set("송신 데이터: 연결 종료")
        self.rx_display_var.set("수신 데이터: 연결 종료")

    def on_closing(self):
        try:
            self.disconnect()
        finally:
            self.master.destroy()

# ---------------------------
# 메인 진입점
# ---------------------------
if __name__ == "__main__":
    root = tk.Tk()
    app = AnemometerTesterApp(root)
    root.mainloop()