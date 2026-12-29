#pragma once

#include "Decision.hpp"
#include "PauseGuard.hpp"
#include "Relief.hpp"
#include "Opening.hpp"
#include "Utils/DebugImageHelper.hpp"
#include <chrono>
#include <meojson/json.hpp>
#include <optional>
#include <utility>

namespace autostory
{
// Lives on the stack of one RoguelikeBattleTaskPlugin::_run. Shared helper calls on
// other threads or outside this scope must be completely transparent.
class Session
{
    using Clock = std::chrono::steady_clock;
    inline static thread_local Session* active = nullptr;
    Session* previous = active;
    std::string theme;
    std::string stage;
    long long battle = Clock::now().time_since_epoch().count();
    Clock::time_point acquired {};
    cv::Mat image;
    int frame = 0;
    int ordinal = 0;
    int last_skill_frame = -1;
    int refresh_frame = -1;
    int promoted_frame = -1;
    int opening_frame = -1;
    Opening opening;
    Relief relief;
    FinishWindow finish_window;
    SkillPacing pacing;
    int held_ready = 0;
    int skipped_frames = 0;
    bool pristine = false;
    bool kills_valid = false;
    bool cost_valid = false;
    int kills = 0;
    int total = 0;
    int cost = 0;
    int ready = 0;
    struct Sample
    {
        int sequence;
        int at;
        cv::Mat before;
        cv::Mat after;
        int observed_at = 0;
    };
    std::optional<Sample> retreat;
    std::optional<Sample> timeout;
    std::optional<Sample> ordinary;
    std::optional<Sample> relief_sample;
    std::optional<Sample> resumed_skill;

    void emit(json::value event) const
    {
        event["schema"] = 1;
        event["battle"] = std::to_string(battle);
        event["theme"] = theme;
        event["stage"] = stage;
        event["seq"] = ordinal;
        event["frame"] = frame;
        LogInfo << "AS_TACTIC" << event.to_string();
    }

public:
    Session(std::string name, std::string level) : theme(std::move(name)), stage(std::move(level))
    {
        active = (theme == "Sami" || theme == "BlackFlow") ? this : nullptr;
    }
    Session(const Session&) = delete;
    Session& operator=(const Session&) = delete;
    ~Session() { active = previous; }

    static bool enabled() { return active != nullptr; }
    static long long tick()
    {
        return std::chrono::duration_cast<std::chrono::milliseconds>(Clock::now().time_since_epoch()).count();
    }
    static bool settling() { return active && active->finish_window.quiet(tick()); }
    static bool refresh_after_skill()
    {
        return active && active->last_skill_frame >= 0 && active->frame == active->last_skill_frame + 1;
    }
    static bool allow_skill(const std::string& name, int x, int y, bool ready)
    {
        if (!active) { return ready; }
        const bool allowed = active->pacing.allow(name, x, y, ready, active->frame, tick());
        if (ready && !allowed) { ++active->held_ready; }
        return allowed;
    }
    static bool spent()
    {
        return active && (active->frame == active->last_skill_frame || active->frame == active->refresh_frame);
    }

    template <class Plans, class Cards, class Tiles, class Field, class Blacklist, class Stop>
    static bool reorder(Plans& plans, const Cards& cards, const Tiles& tiles, const Field& field,
                        const Blacklist& blocked, Stop stop)
    {
        if (!active) {
            return false;
        }
        auto& s = *active;
        const bool opening = s.theme == "Sami" && s.stage == "还之彼身" && s.ordinal == 0;
        auto live = [&]() -> long long {
                using namespace std::chrono;
                if (!s.pristine || !s.cost_valid || !s.kills_valid || s.ready < (opening ? 1 : 2) || stop() ||
                    battle_screen(s.image) != Screen::Running || stop()) {
                    return -1;
                }
                const auto now = Clock::now();
                if (now - s.acquired > milliseconds(650)) {
                    return -1;
                }
                return duration_cast<milliseconds>(now.time_since_epoch()).count();
            };
        auto decision = opening ?
            s.opening.choose(s.frame, s.kills, s.total, s.cost, plans, cards, tiles, field, blocked, live) :
            s.relief.choose(s.theme, s.stage, s.frame, s.kills, s.total, s.cost,
                            plans, cards, tiles, field, blocked, live);
        if (decision == Relief::Result::Refresh) {
            s.refresh_frame = s.frame;
            return true;
        }
        if (decision == Relief::Result::Promote) {
            if (opening) { s.opening_frame = s.frame; }
            else { s.promoted_frame = s.frame; }
        }
        return false;
    }

    static bool running_before_skill()
    {
        return active && !active->image.empty() && battle_screen(active->image) == Screen::Running;
    }

    static void pause_result(const ResumeResult& result, const cv::Mat& paused, const cv::Mat& running)
    {
        if (active) {
            if (!active->resumed_skill && std::string_view(result.status) == "resumed"
                && !paused.empty() && !running.empty()) {
                active->resumed_skill = Sample { active->ordinal, active->frame, paused, running };
            }
            active->emit(json::object {
                { "event", "skill_resume" }, { "status", result.status },
                { "reads", result.frames }, { "clicks", result.clicks }
            });
        }
    }

    void observe(const cv::Mat& input, Clock::time_point start)
    {
        acquired = start;
        ++frame;
        image = input;
        pristine = !input.empty();
        kills_valid = cost_valid = false;
        ready = 0;
        for (auto* slot : { &retreat, &timeout, &ordinary, &relief_sample }) {
            if (pristine && *slot && (*slot)->observed_at == 0) {
                (*slot)->after = input;
                (*slot)->observed_at = frame;
            }
        }
    }

    static void state(bool kill_ok, bool cost_ok, int count, int maximum, int dp, int available)
    {
        if (active) {
            active->kills_valid = kill_ok;
            active->cost_valid = cost_ok;
            active->kills = count;
            active->total = maximum;
            active->cost = dp;
            active->ready = available;
            active->finish_window.observe(kill_ok, count, maximum, tick());
            if (settling()) {
                ++active->skipped_frames;
            }
        }
    }

    template <typename F>
    static bool attempt(const char* cause, std::string unit, int x, int y, bool agrees, F&& original)
    {
        if (!active) {
            return original();
        }
        auto& s = *active;
        const auto start = Clock::now();
        const Situation view {
            cause, unit, agrees, s.pristine, s.kills_valid, s.cost_valid, s.kills, s.total, s.ready
        };
        const auto advice = assess(view);
        ++s.ordinal;
        const bool promoted = view.cause == "deploy" && s.promoted_frame == s.frame;
        auto& sample = promoted ? s.relief_sample : view.cause.starts_with("timeout") ? s.timeout :
                       view.cause.ends_with("retreat") ? s.retreat : s.ordinary;
        if (!sample && !s.image.empty()) {
            sample = Sample { s.ordinal, s.frame, s.image, {} };
        }
        using namespace std::chrono;
        s.emit(json::object {
            { "event", "proposal" }, { "cause", cause }, { "unit", unit }, { "x", x }, { "y", y },
            { "identity_matches", agrees }, { "fresh", s.pristine },
            { "kills_valid", s.kills_valid }, { "cost_valid", s.cost_valid },
            { "kills", s.kills }, { "total", s.total }, { "cost", s.cost }, { "available", s.ready },
            { "age_ms", duration_cast<milliseconds>(start - s.acquired).count() },
            { "checked_frame", view.cause == "deploy" && s.refresh_frame == s.frame - 1 ? s.refresh_frame : 0 },
            { "relief", promoted },
            { "opening_guard", view.cause == "deploy" && s.opening_frame == s.frame },
            { "advice", advice.action }, { "reason", advice.reason }, { "mode", "observe" }
        });
        s.pristine = false;
        if (view.cause == "skill") {
            s.last_skill_frame = s.frame;
        }
        const auto dispatch = Clock::now();
        const bool ok = original();
        const auto finish = Clock::now();
        if (view.cause == "skill") {
            s.pacing.returned(unit, x, y, tick());
        }
        else if (ok && (view.cause == "deploy" || view.cause == "fallback_deploy")) {
            s.pacing.deployed(unit);
        }
        s.relief.returned(view.cause, unit, x, y, ok);
        // This return value confirms only the MAA call, never the game result.
        s.emit(json::object {
            { "event", "returned" }, { "ok", ok },
            { "dispatch_us", duration_cast<microseconds>(dispatch - s.acquired).count() },
            { "helper_ms", duration_cast<milliseconds>(finish - dispatch).count() }
        });
        return ok;
    }

    void finish() const
    {
        if (held_ready) {
            LogInfo << "AS_PACING" << std::to_string(battle) << "deferred_ready_checks" << held_ready;
        }
        if (skipped_frames) {
            LogInfo << "AS_SETTLING" << std::to_string(battle) << "full_counter_frames" << skipped_frames;
        }
        // No extra screenshots or disk image writes on the decision path.
        if (resumed_skill) {
            const auto& pair = *resumed_skill;
            const auto id = std::to_string(battle) + "-" + std::to_string(pair.sequence);
            try {
                const auto dir = asst::utils::path("debug/skill_resume");
                asst::utils::save_debug_image(pair.before, dir, false, "", id + "-paused", "jpg");
                asst::utils::save_debug_image(pair.after, dir, false, "", id + "-running", "jpg");
            }
            catch (const std::exception& e) {
                LogWarn << "Skill resume sample unavailable" << e.what();
            }
        }
        for (const auto* sample : { &ordinary, &retreat, &timeout, &relief_sample }) {
            if (!*sample) {
                continue;
            }
            const auto& item = **sample;
            const auto id = std::to_string(battle) + "-" + std::to_string(item.sequence);
            try {
                const auto dir = asst::utils::path("debug/tactics");
                const bool before = asst::utils::save_debug_image(item.before, dir, false, "", id + "-before", "jpg");
                const bool after = asst::utils::save_debug_image(item.after, dir, false, "", id + "-after", "jpg");
                emit(json::object {
                    { "event", "sample" }, { "sample_seq", item.sequence },
                    { "from", item.at }, { "to", item.observed_at }, { "before", before }, { "after", after }
                });
            }
            catch (const std::exception& e) {
                LogWarn << "Tactical sample unavailable" << e.what();
            }
        }
    }
};
} // namespace autostory
