"""Build the observation core without changing the installed DLLs or the MAA checkout."""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import subprocess

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SOURCE = ROOT.parent / "skill_timing_rl/maa_src"
BUILD = ROOT / "_build-tactics"
VERSION = "v6.21.1-tactics.opening5"
SOURCES = {
    "BattleHelper.cpp": "2351dd90e9012428bec7882ec95d5a6db45c4640c60509fb80c10f97886c15d6",
    "Roguelike/RoguelikeBattleTaskPlugin.cpp": "7aac35023ce9cc8d9bda34fbdacdca34187dfed55444f60e232098970488b2b2",
}


def replace(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f"Unexpected number of sites for {old!r}: {text.count(old)}")
    return text.replace(old, new)


def attempt(source, unit, loc, matches, call):
    coords = f"{loc}.x, {loc}.y" if loc else "-1, -1"
    return (f'autostory::Session::attempt("{source}", {unit}, {coords}, {matches}, '
            f'[&] {{ return {call}; }})')


def instrument(name, text):
    anchor = '#include "' + Path(name).stem + '.h"'
    text = replace(text, anchor, anchor + '\n#include "Observer.hpp"')
    if name == "BattleHelper.cpp":
        # Skill availability is known here, before use_skill clicks the operator.
        call = "use_skill(loc, 0)"
        matches = "m_used_tiles.contains(loc) && m_used_tiles.at(loc) == oper_tag"
        wrapped = attempt("skill", "oper_tag.name", "loc", matches, call)
        text = replace(text, f"if (!{call}) {{", f"if (!{wrapped}) {{")
        text = replace(text, "        if (!is_skill_ready(loc, image)) {",
                       "        if (autostory::Session::spent()) { return used; }\n"
                       "        if (!autostory::Session::allow_skill(oper_tag.name, loc.x, loc.y, "
                       "is_skill_ready(loc, image))) {")
        # Scope this strictly to click_skill. Deployment, retreat, and non-pilot tasks
        # keep the upstream ProcessTask, including all of its ordinary callbacks.
        pause = "    if (timeout_ms == 0 && deploy_with_pause) {"
        text = replace(text, pause, """    const bool protected_skill = autostory::Session::enabled();
    auto resume_after_skill = [&]() {
        if (!protected_skill) {
            ProcessTask(this_task(), { "BattlePauseCancel" }).run();
            return;
        }
        const auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(2400);
        cv::Mat paused, running;
        const auto outcome = autostory::resume_skill(pausing,
            [&] {
                const auto current = m_inst_helper.ctrler()->get_image();
                const auto state = autostory::battle_screen(current);
                if (state == autostory::Screen::Paused) { paused = current; }
                if (state == autostory::Screen::Running) { running = current; }
                return state;
            },
            [&] { return m_inst_helper.need_exit() || std::chrono::steady_clock::now() >= deadline; },
            [&] { return m_inst_helper.ctrler()->click(Point { 1200, 50 }); });
        autostory::Session::pause_result(outcome, paused, running);
    };
    if (timeout_ms == 0 && deploy_with_pause &&
        (!protected_skill || autostory::Session::running_before_skill())) {""")
        for indent in ("            ", "    "):
            block = (indent + "if (pausing) {\n" + indent +
                     '    ProcessTask(this_task(), { "BattlePauseCancel" }).run();\n' + indent + "}")
            text = replace(text, block, indent + "if (pausing) { resume_after_skill(); }")
        return text
    text = replace(text, "    bool timeout = false;",
                   "    autostory::Session observer(m_config->get_theme(), m_stage_name);\n"
                   "    bool timeout = false;")
    text = replace(text, "    if (!m_first_deploy) {\n        use_all_ready_skill(image);",
                   "    if (!m_first_deploy && !autostory::Session::settling() &&\n"
                   "        !autostory::Session::refresh_after_skill()) {\n        use_all_ready_skill(image);")
    text = replace(text, "        use_all_ready_skill(image);",
                   "        use_all_ready_skill(image);\n"
                   "        if (autostory::Session::spent()) { return true; }")
    text = replace(text, "        image_prev = std::move(image);",
                   "        if (autostory::Session::spent()) { image_prev.release(); continue; }\n"
                   "        image_prev = std::move(image);")
    text = replace(text, "        image = ctrler()->get_image();\n        if (!do_once",
                   "        const auto capture_start = std::chrono::steady_clock::now();\n"
                   "        image = ctrler()->get_image();\n        observer.observe(image, capture_start);\n"
                   "        if (!do_once")
    text = replace(text, '    auto info = basic_info_with_what("RoguelikeCombatEnd");',
                   '    observer.finish();\n    auto info = basic_info_with_what("RoguelikeCombatEnd");')
    text = replace(text, "    update_cost(image, image_prev);\n    update_kills(image, image_prev);",
                   "    const bool cost_ok = update_cost(image, image_prev);\n"
                   "    const bool kills_ok = update_kills(image, image_prev);")
    text = replace(text, "    if (do_best_deploy())",
                   "    autostory::Session::state(kills_ok, cost_ok, m_kills, m_total_kills, m_cost,\n"
                   "                               static_cast<int>(cur_available_count));\n"
                   "    if (autostory::Session::settling()) { return true; }\n"
                   "    if (do_best_deploy())")
    sort = "    std::sort(deploy_plan_list.begin(), deploy_plan_list.end());"
    text = replace(text, sort, sort + """
    if (autostory::Session::reorder(deploy_plan_list, m_cur_deployment_opers, m_used_tiles,
                                    m_battlefield_opers, m_blacklist_location, [&] { return need_exit(); })) {
        return true;
    }
    if (autostory::Session::enabled() && need_exit()) { return true; }""")
    for source, loc in (("script_retreat", "info.location"), ("timeout_retreat", "loc")):
        call = f"retreat_oper({loc})"
        tag = f"m_used_tiles.at({loc})"
        matches = f"m_battlefield_opers.contains({tag}) && m_battlefield_opers.at({tag}) == {loc}"
        text = replace(text, call + ";", attempt(source, tag + ".name", loc, matches, call) + ";")
    for cause, unit, loc, matches, original in [
        ("timed_retreat", "oper_tag.name", "loc",
         "m_used_tiles.contains(loc) && m_used_tiles.at(loc) == oper_tag",
         "asst::BattleHelper::retreat_oper(oper_tag.role, oper_tag.name)"),
        ("timeout_exit", '""', None, "false", "abandon()"),
        ("deploy", "deploy_plan.oper_name", "deploy_plan.placed", "false",
         "deploy_oper(deploy_plan.role, deploy_plan.oper_name, deploy_plan.placed, deploy_plan.direction)"),
        ("fallback_deploy", "best_oper.name", "placed_loc", "false",
         "deploy_oper(best_oper.role, best_oper.name, placed_loc, direction)"),
    ]:
        text = replace(text, original + ";", attempt(cause, unit, loc, matches, original) + ";")
    return text


def prepare():
    generated = {}
    for name, expected in SOURCES.items():
        raw = (SOURCE / "src/MaaCore/Task" / name).read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError(f"Source changed, review hooks before rebuilding: {name}")
        generated[name] = instrument(name, raw.decode("utf-8").replace("\r\n", "\n"))
    for name, content in generated.items():
        path = BUILD / "overlay" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists() or path.read_text(encoding="utf8") != content:
            path.write_text(content, encoding="utf8", newline="\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--prepare-only", action="store_true")
    args = parser.parse_args()
    prepare()
    if args.prepare_only:
        return
    subprocess.run(["cmake", "-S", SOURCE, "-B", BUILD, "-G", "Visual Studio 17 2022", "-A", "x64",
                    f"-DCMAKE_PROJECT_MAA_INCLUDE={(HERE / 'overlay.cmake').as_posix()}",
                    f"-DMAA_HASH_VERSION={VERSION}", "-DWITH_HASH_VERSION=OFF", "-DBUILD_WPF_GUI=OFF",
                    "-DBUILD_DEBUG_DEMO=OFF", "-DINSTALL_RESOURCE=OFF", "-DINSTALL_PYTHON=OFF"], check=True)
    for config in ("Debug", "Release"):
        subprocess.run(["cmake", "--build", BUILD, "--target", "MaaCore", "--config", config,
                        "--parallel", "2"], check=True)


if __name__ == "__main__":
    main()
