"""What the shipped lambdas would write to the inverter, per device-file settings.

Takes the boot lambda that sets the discharge cut-off (core/heal.yaml) and the reconcile
scripts (adapters/common/voltronic-sync.yaml) out of the resolved ESPHome config, builds
them on the host against fake entities and records every write. So it runs the code that
ships, with the substitutions as a device file sets them, but no inverter: whether a real
one accepts a value, or keeps it in the same register, is not covered.

Needs ESPHome and g++. Nothing is flashed.

Usage:
    python tools/inverter_writes_test.py
"""
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'tools'))
from esphome_check import REPO_DIRS, dummy_secrets  # noqa: E402
from helpers_test import STUB_H  # noqa: E402

MUST = 'examples/must-pv18.yaml'


class Loader(yaml.SafeLoader):
    """`esphome config` output: custom tags (!lambda and the like) become plain values."""


Loader.add_multi_constructor('!', lambda loader, _tag, node: (
    loader.construct_scalar(node) if isinstance(node, yaml.ScalarNode)
    else loader.construct_sequence(node, deep=True) if isinstance(node, yaml.SequenceNode)
    else loader.construct_mapping(node, deep=True)))


def resolve(cfg_rel: str, settings: dict) -> dict:
    """The resolved config of an example with `settings` added to its substitutions."""
    with tempfile.TemporaryDirectory() as tmp:
        for d in REPO_DIRS:
            shutil.copytree(ROOT / d, Path(tmp) / d)
        cfg = Path(tmp) / cfg_rel
        text = cfg.read_text(encoding='utf-8')
        extra = ''.join(f'  {k}: "{v}"\n' for k, v in settings.items())
        assert text.count('\nsubstitutions:\n') == 1
        cfg.write_text(text.replace('\nsubstitutions:\n', '\nsubstitutions:\n' + extra), encoding='utf-8')
        (cfg.parent / 'secrets.yaml').write_text(dummy_secrets(cfg), encoding='utf-8')
        r = subprocess.run(['esphome', 'config', cfg.name], cwd=cfg.parent, capture_output=True,
                           text=True, encoding='utf-8')
        if r.returncode:
            raise SystemExit(f'{cfg_rel} {settings}: esphome config failed\n{r.stdout}{r.stderr}')
    return yaml.load(r.stdout[re.search(r'^\w+:', r.stdout, re.M).start():], Loader)


def lambdas(node) -> list:
    """Every lambda under a node, in order."""
    if isinstance(node, dict):
        return [x for k, v in node.items() for x in ([v] if k == 'lambda' else lambdas(v))]
    if isinstance(node, list):
        return [x for v in node for x in lambdas(v)]
    return []


PREAMBLE = r'''
#include <cstdio>
#include <cmath>
#include <string>
#include "blackout_helpers.h"
#define id(x) x
#define ESP_LOGI(...) do {} while (0)
#define ESP_LOGW(...) do {} while (0)
using std::isnan;
static uint32_t now_ms = 1000000;
static uint32_t millis() { return now_ms; }
struct Clock { int hour = 12; bool is_valid() const { return true; } };
struct Time { Clock now() const { return Clock{}; } } homeassistant_time;
struct Number {
  const char *name; float state; float v = 0;
  Number &make_call() { return *this; }
  void set_value(float x) { v = x; }
  void perform() { state = v; printf("%s=%.1f\n", name, v); }
};
struct Select {
  const char *name; std::string state; std::string v;
  std::string current_option() const { return state; }
  Select &make_call() { return *this; }
  void set_option(const std::string &x) { v = x; }
  void perform() { state = v; printf("%s=%s\n", name, v.substr(0, 3).c_str()); }
};
// The inverter before the first pass: 80 A, solar and utility, stops that differ from ours.
static Number grid_charger_amps{"amps", 80}, batt_stop_chg{"stop", 1}, batt_stop_dischg{"dstop", 1};
static Select charger_source_priority{"prio", "SNU (Solar and utility)"};
static Select energy_use_mode{"mode", "UTI (Utility only)"};
static Select solar_use_aim{"aim", "BLU (Battery, Load, Utility)"};
static bool hands_off = false, grid_present = true, boot_notifications_suppressed = true;
static bool charge_active = false, bi_d_session = false;
static uint32_t bi_data_ms = 999000;
static int bi_d_house = -1, bi_d_permit = -1, bi_d_solar = -1;
static float bi_d_amps = NAN, bi_d_stop_soc = NAN, bi_d_dstop_soc = NAN;
static float cmd_discharge_stop = 0, cmd_stop_soc = 0, active_stop_voltage = 0, active_target_soc = 0;
static blackout::RegSync bi_rs_mode, bi_rs_prio, bi_rs_amps, bi_rs_stop, bi_rs_dstop, bi_rs_aim;
'''


def build(cfg: dict) -> str:
    """Host program around the shipped lambdas: boot, one day-time charge pass, manual sag guard."""
    out = [PREAMBLE]
    for name in ('bi_house', 'bi_grid_permit', 'bi_charge_limit', 'bi_charge_stop', 'bi_discharge_stop',
                 'bi_solar_priority', 'bi_manual_amps', 'bi_sync'):
        script = next(s for s in cfg['script'] if s['id'] == name)
        params = ', '.join(f'{t} {n}' for n, t in (script.get('parameters') or {}).items())
        body, = lambdas(script['then'])
        out.append(f'struct {name}_t {{ void execute({params}) {{\n{body}\n}} }} {name};')
    boot, = [x for x in lambdas(cfg['esphome']['on_boot']) if 'cmd_discharge_stop' in x]
    out.append(f'static void boot() {{\n{boot}\n}}')
    out.append('''int main() {
  boot();
  bi_house.execute(1); bi_charge_limit.execute(15); bi_charge_stop.execute(60);
  bi_solar_priority.execute(0); bi_grid_permit.execute(true, true);
  bi_sync.execute();
  now_ms += 100000; bi_data_ms = now_ms;
  bi_manual_amps.execute(5);
}''')
    return '\n'.join(out)


def writes(cfg_rel: str, **settings):
    """List of writes, or None when the firmware refuses to build."""
    code = build(resolve(cfg_rel, settings))
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        (t / 'user_interface.h').write_text(STUB_H, encoding='utf-8')
        shutil.copy(ROOT / 'components/blackout/blackout_helpers.h', t)
        (t / 't.cpp').write_text(code, encoding='utf-8')
        cxx = shutil.which('g++') or shutil.which('clang++') or 'c++'
        r = subprocess.run([cxx, '-std=c++17', '-DUSE_ESP8266', '-I', tmp, str(t / 't.cpp'), '-o', str(t / 't')],
                           capture_output=True, text=True)
        if r.returncode:
            if 'batt_stop_dischg_v does not fit' in r.stderr:
                return None
            raise SystemExit(r.stderr)
        return subprocess.run([str(t / 't')], capture_output=True, text=True, check=True).stdout.split()


def main() -> int:
    # The inverter starts in SNU + UTI, so a day session leaves the priority and mode alone.
    # The 48 V list is what v1.0.0 writes; this test, run on that release, gives the same.
    v48 = ['amps=15.0', 'stop=53.8', 'dstop=49.0', 'aim=LBU', 'amps=5.0']
    v24 = ['amps=15.0', 'stop=26.9', 'dstop=24.5', 'aim=LBU', 'amps=5.0']
    cases = [
        ('48 V, defaults', MUST, {}, v48),
        ('48 V, 49.0 set by hand', MUST, {'batt_stop_dischg_v': '49.0'}, v48),
        ('24 V, only the cell count set', MUST, {'battery_cells_s': '8'}, v24),
        ('24 V, own cut-off', MUST, {'battery_cells_s': '8', 'batt_stop_dischg_v': '24.0'},
         [w.replace('24.5', '24.0') for w in v24]),
        ('24 V pack with a 48 V cut-off', MUST, {'battery_cells_s': '8', 'batt_stop_dischg_v': '49.0'}, None),
        ('48 V pack with a 24 V cut-off', MUST, {'batt_stop_dischg_v': '24.5'}, None),
        ('48 V, read only', MUST, {'read_only': '1'}, []),
        ('24 V, read only', MUST, {'read_only': '1', 'battery_cells_s': '8'}, []),
        ('untested adapter, read_only 0', 'examples/growatt-spf.yaml', {'read_only': '0'}, []),
    ]
    fails = 0
    for name, cfg, settings, want in cases:
        got = writes(cfg, **settings)
        ok = got == want
        fails += not ok
        show = 'build refused' if got is None else ' '.join(got) or 'no writes'
        print(f'{"ok  " if ok else "FAIL"} {name}: {show}' + ('' if ok else f' (expected {want})'))
    print(f'FAILED {fails}' if fails else 'ALL PASSED')
    return 1 if fails else 0


if __name__ == '__main__':
    sys.exit(main())
