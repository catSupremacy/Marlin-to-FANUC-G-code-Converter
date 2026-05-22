#!/usr/bin/env python3
# converter from Ender3-style G-code to Haas (no E axis) using M08/M09 for extrusion
import argparse
import os
import sys
import re
import time
from typing import Tuple

PARAM_RE = re.compile(r'([A-Za-z])([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)')
S_PARAM_RE = re.compile(r'(?i)S[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?')
MM_TO_INCH = 1.0 / 25.4
INVALID_M_CODES = {'M104', 'M105', 'M106', 'M107', 'M109'}
ZERO_EPS = 1e-6
MAX_FEED_RATE = 199.0

def split_comment(line: str) -> Tuple[str,str]:
    # Extract comment text from either semicolon-style or parenthesis-style comments.
    # Return (code_without_comment, comment_text) where comment_text has no delimiters.
    semicol = line.find(';')
    if semicol != -1:
        return line[:semicol].strip(), line[semicol+1:].rstrip().strip()
    # find first (...) comment and extract its inner text
    m = re.search(r'\((.*?)\)', line)
    if m:
        code_no_paren = re.sub(r'\(.*?\)', '', line)
        return code_no_paren.strip(), m.group(1).strip()
    return line.strip(), ''

def parse_params(token_str: str) -> dict:
    return {k.upper(): float(v) for k, v in PARAM_RE.findall(token_str)}

def cap_feedrate(feedrate: float) -> float:
    return min(feedrate, MAX_FEED_RATE)

def format_move(cmd: str, params: dict) -> str:
    parts = [cmd]
    for k in ('X','Y','Z','I','J','K','R','F'):
        if k in params:
            v = params[k]
            parts.append(f"{k}{v:.4f}" if isinstance(v, float) else f"{k}{v}")
    return ' '.join(parts)

def sanitize_output_code(code: str) -> str:
    # Remove any S callout (e.g., S0, S255, S1200) and invalid hotend/fan M-codes.
    code = S_PARAM_RE.sub('', code)
    code = re.sub(r'\s+', ' ', code).strip()
    if not code:
        return ''
    # Drop standalone feedrate-only lines and feed-only G1 blocks.
    if re.match(r'(?i)^F[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?$', code):
        return ''
    if re.match(r'(?i)^G0?1\s+F[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?$', code):
        return ''
    cmd = code.split()[0].upper()
    if cmd in INVALID_M_CODES:
        return ''
    return code

def is_duplicate_setup_line(code: str, cmd: str, params: dict) -> bool:
    # Remove embedded program headers and repeated machine setup from source file.
    if re.match(r'^O\d+$', cmd):
        return True

    compact = ' '.join(code.upper().split())
    if compact == 'G55 G90 G17':
        return True

    # duplicate machine zero positioning block line
    if cmd in ('G0', 'G00') and 'X' in params and 'Y' in params and 'Z' not in params:
        if abs(params['X']) <= ZERO_EPS and abs(params['Y']) <= ZERO_EPS:
            return True

    # duplicate tool length offset setup line
    if cmd == 'G43' and 'H' in params and abs(params['H'] - 9.0) <= ZERO_EPS:
        return True

    return False

def convert(in_path: str, out_path: str, min_extrude: float = 1e-6):
    e_mode_absolute = True  # M82 default (absolute E)
    last_e = 0.0
    extruding = False
    last_written_cmd = None
    # get base filename for program number
    base_name = os.path.splitext(os.path.basename(in_path))[0]
    
    with open(in_path, 'r', encoding='utf-8') as fin, open(out_path, 'w', encoding='utf-8') as fout:
        def write_sanitized(code_text: str, comment_text: str = '') -> None:
            nonlocal last_written_cmd
            sanitized = sanitize_output_code(code_text)
            if sanitized:
                fout.write(sanitized + ((" (" + comment_text + ")") if comment_text else '') + '\n')
                last_written_cmd = sanitized.split()[0].upper()
            else:
                fout.write((("(" + comment_text + ")") if comment_text else '') + '\n')
                last_written_cmd = None

        # Write Haas header
        fout.write('%\n')
        fout.write(f'O7002 ({base_name})\n')
        fout.write('G20 (inch mode)\n')
        fout.write('G55 G90 G17\n')
        fout.write('G00 X0. Y0.\n')
        fout.write('G43 H09 Z0.0079\n')  # 0.2mm in inches
        fout.write('\n')
        
        for raw in fin:
            line = raw.rstrip('\n')
            code, comment = split_comment(line)
            code = sanitize_output_code(code)
            if not code:
                fout.write((('(' + comment + ')') if comment else '') + '\n')
                continue

            toks = code.split()
            cmd = toks[0].upper()
            params = parse_params(code)

            # Ignore all input after first program end marker.
            if cmd == 'M30':
                break

            # Remove duplicated startup/program-identification lines found in source.
            if is_duplicate_setup_line(code, cmd, params):
                continue

            # Track E mode and G90/G91 passthrough
            if cmd in ('M82', 'M83', 'G90', 'G91', 'G92') and ('E' in params or cmd in ('M82','M83','G90','G91')):
                # handle E mode switches
                if cmd == 'M82':
                    e_mode_absolute = True
                    continue
                if cmd == 'M83':
                    e_mode_absolute = False
                    continue
                if cmd in ('G90','G91'):
                    write_sanitized(cmd, comment); continue
                if cmd == 'G92' and 'E' in params:
                    # set extruder position
                    last_e = params['E'] if e_mode_absolute else params['E']
                    continue

            # Movement commands that may include E
            if cmd in ('G0','G1','G2','G3','G02','G03'):
                has_E = 'E' in params
                delta_e = 0.0
                if has_E:
                    if e_mode_absolute:
                        delta_e = params['E'] - last_e
                    else:
                        delta_e = params['E']
                # Decide coolant/extrusion state
                will_extrude = has_E and delta_e > min_extrude
                if will_extrude and not extruding:
                    fout.write('M08\n')
                    last_written_cmd = 'M08'
                    extruding = True
                if not will_extrude and extruding and (not has_E or delta_e <= min_extrude):
                    fout.write('M09\n')
                    last_written_cmd = 'M09'
                    extruding = False
                # Output move without E parameter - convert mm to inches
                move_params = {}
                for k in ('X','Y','Z','I','J','K','R'):
                    if k in params:
                        move_params[k] = params[k] * MM_TO_INCH
                if extruding:
                    if 'F' in params:
                        move_params['F'] = cap_feedrate(params['F'] * MM_TO_INCH)  # slicer feedrate mm/min -> in/min
                elif 'F' in params:
                    move_params['F'] = cap_feedrate(params['F'] * MM_TO_INCH)  # feedrate also mm/min to in/min

                has_position = any(k in move_params for k in ('X', 'Y', 'Z'))
                if has_position:
                    write_sanitized(format_move(cmd, move_params), comment)
                else:
                    # if move had only E (retract/prime), emit only coolant toggle (handled above), else preserve line
                    if not has_E:
                        write_sanitized(code, comment)
                # update last_e
                if has_E:
                    if e_mode_absolute:
                        last_e = params['E']
                    else:
                        last_e += params['E']
                continue

            # For other lines, pass through but strip E axis movements if present
            if 'E' in params and (cmd.startswith('T') is False):
                # remove E and convert coordinates to inches
                params_no_e = {}
                for k, v in params.items():
                    if k != 'E':
                        if k in ('X','Y','Z','F'):
                            converted_value = v * MM_TO_INCH
                            params_no_e[k] = cap_feedrate(converted_value) if k == 'F' else converted_value
                        else:
                            params_no_e[k] = v
                if params_no_e:
                    write_sanitized(format_move(cmd, params_no_e), comment)
                else:
                    # nothing left meaningful; skip or write original as comment
                    fout.write((('(' + comment + ')') if comment else '') + '\n')
                # update last_e on explicit E setting (G10/G11/G92 handled earlier)
                continue

            # default passthrough: write code and emit comment in parentheses
            write_sanitized(code, comment)

        # ensure extrusion off at end
        if extruding:
            fout.write('M09\n')
            last_written_cmd = 'M09'
        
        # Write Haas footer
        if last_written_cmd != 'G91':
            fout.write('G91\n')
        fout.write('G00 Z2.0\n')
        fout.write('G90\n')
        fout.write('G00 X0.\n')
        fout.write('M30\n')
        fout.write('%\n')

if __name__ == '__main__':
    p = argparse.ArgumentParser(description='Convert Ender3-style G-code to Haas mill with M08/M09 extrusion control.')
    p.add_argument('input', nargs='?', help='Input G-code file or directory')
    p.add_argument('output', nargs='?', help='Output G-code file or directory')
    p.add_argument('--min-extrude', type=float, default=1e-6, help='Minimum delta E to count as extrusion')
    args = p.parse_args()

    def choose_file_from_dir(dirpath: str):
        files = sorted([f for f in os.listdir(dirpath) if os.path.isfile(os.path.join(dirpath, f)) and os.path.splitext(f)[1].lower() in ('.g', '.gcode', '.gc')])
        if not files:
            return None
        print(f"G-code files in {dirpath}:")
        for i, f in enumerate(files, 1):
            print(f"  {i}: {f}")
        sel = input("Select file number or type path: ").strip()
        if sel.isdigit():
            idx = int(sel) - 1
            if 0 <= idx < len(files):
                return os.path.abspath(os.path.join(dirpath, files[idx]))
        if sel:
            if os.path.isdir(sel):
                return choose_file_from_dir(sel)
            return os.path.abspath(sel)
        return None

    input_path = args.input
    if input_path:
        input_path = os.path.expanduser(input_path)
        if os.path.isdir(input_path):
            chosen = choose_file_from_dir(input_path)
            if not chosen:
                print("No .g/.gcode files found in directory."); sys.exit(1)
            input_path = chosen
        else:
            input_path = os.path.abspath(input_path)
    else:
        # default folder (press Enter to keep)
        default_dir = r"C:\Users\ahaus\.vscode\Input_Files"
        ip = input(f"Input folder [{default_dir}]: ").strip()
        dir_to_use = os.path.expanduser(ip or default_dir)
        if os.path.isdir(dir_to_use):
            chosen = choose_file_from_dir(dir_to_use)
            if not chosen:
                print("No .g/.gcode files found in directory."); sys.exit(1)
            input_path = chosen
        else:
            # allow user to enter a specific file path
            if os.path.isfile(dir_to_use):
                input_path = os.path.abspath(dir_to_use)
            else:
                print(f"Path not found: {dir_to_use}"); sys.exit(1)

    if not os.path.isfile(input_path):
        print(f"Input file not found: {input_path}"); sys.exit(1)

    base = os.path.splitext(os.path.basename(input_path))[0]
    output_path = args.output
    if output_path:
        output_path = os.path.expanduser(output_path)
        # if user gave an existing directory, write file into it
        if os.path.isdir(output_path):
            output_path = os.path.join(os.path.abspath(output_path), base + '_haas.nc')
        else:
            output_path = os.path.abspath(output_path)
    else:
        default_output_dir = r"C:\Users\ahaus\.vscode\Output_Files"
        default_out = os.path.join(default_output_dir, base + '_haas.nc')
        out = input(f"Output file [{default_out}]: ").strip()
        output_path = os.path.abspath(os.path.expanduser(out)) if out else default_out

    # if user accidentally provided a path that currently points to a directory (race or earlier check missed),
    # ensure we use a filename inside that directory
    if os.path.isdir(output_path):
        output_path = os.path.join(os.path.abspath(output_path), base + '_haas.nc')

    out_dir = os.path.dirname(output_path) or '.'
    try:
        os.makedirs(out_dir, exist_ok=True)
    except Exception as e:
        print(f"Cannot create output directory {out_dir}: {e}"); sys.exit(1)

    if not os.access(input_path, os.R_OK):
        print(f"Cannot read input file: {input_path}"); sys.exit(1)
    try:
        # final guard: opening a directory will raise; ensure output_path is not a directory
        if os.path.isdir(output_path):
            raise Exception(f"Output path is a directory: {output_path}")
        with open(output_path, 'w', encoding='utf-8'):
            pass
    except Exception as e:
        print(f"Cannot write output file {output_path}: {e}"); sys.exit(1)

    start_time = time.perf_counter()
    convert(input_path, output_path, args.min_extrude)
    elapsed_seconds = time.perf_counter() - start_time
    print(f"Conversion complete in {elapsed_seconds:.2f} seconds. Output saved to: {output_path}")