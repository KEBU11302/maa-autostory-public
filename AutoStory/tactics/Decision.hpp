#pragma once

#include <string_view>
#include <map>
#include <string>

namespace autostory
{
// An input acknowledgement is not proof that the ready icon went away.
// Start the per-unit timer at completion, not before a potentially slow tap.
class SkillPacing
{
    struct Entry
    {
        int x, y;
        int attempts = 0;
        int dark_frame = -1;
        long long next = 0;
    };
    std::map<std::string, Entry, std::less<>> recent;

public:
    bool allow(std::string_view name, int x, int y, bool ready, int frame, long long now)
    {
        auto it = recent.find(name);
        if (it == recent.end() || it->second.x != x || it->second.y != y) {
            return ready;
        }
        auto& e = it->second;
        if (!ready) {
            if (e.dark_frame >= 0 && frame == e.dark_frame + 1) {
                recent.erase(it);
            }
            else {
                e.dark_frame = frame;
            }
            return false;
        }
        e.dark_frame = -1;
        return now >= e.next;
    }

    void returned(const std::string& name, int x, int y, long long now)
    {
        auto& e = recent.try_emplace(name, Entry { x, y }).first->second;
        if (e.x != x || e.y != y || now - e.next > 30000) {
            e = Entry { x, y };
        }
        constexpr int delays[] = { 2000, 6000, 15000, 30000 };
        e.next = now + delays[e.attempts];
        if (e.attempts < 3) { ++e.attempts; }
        e.dark_frame = -1;
    }

    void deployed(const std::string& name) { recent.erase(name); }
};

// No controller or image dependencies. The offline replay runs this exact policy.
// A full counter is a hint, never a result. Leave the end of battle to the
// native checks. Bound the delay even if the same incorrect reading persists.
class FinishWindow
{
    long long start = -1;
    int last_total = 0;
    bool full = false;

public:
    bool quiet(long long now) const
    {
        return full && start >= 0 && now >= start && now - start < 2600;
    }

    void observe(bool valid, int kills, int total, long long now)
    {
        full = valid && total > 0 && total == last_total && kills == total;
        if (valid && total > 0) {
            last_total = total;
        }
        if (full && start < 0) {
            start = now;
        }
    }
};

struct Situation
{
    std::string_view cause;
    std::string_view unit;
    bool identity_matches = false;
    bool observed_after_input = false;
    bool kills_valid = false;
    bool cost_valid = false;
    int kills = 0;
    int total = 0;
    int available = 0;
};

struct Advice
{
    const char* action;
    const char* reason;
};

constexpr Advice assess(const Situation& s)
{
    if (s.cause == "timeout_exit" || s.cause == "timeout_retreat") {
        return { "review_stall", "elapsed_time_only" };
    }
    if (!s.observed_after_input) {
        return { "refresh", "action_since_frame" };
    }
    if (s.cause == "deploy" || s.cause == "fallback_deploy") {
        if (s.unit.empty() || !s.cost_valid || s.available < 1) {
            return { "refresh", "deployment_unverified" };
        }
        return { "consider_deploy", "available_in_bar" };
    }
    if (!s.identity_matches || s.unit.empty()) {
        return { "refresh", "ambiguous_occupant" };
    }
    if (s.cause == "skill") {
        return { "consider_skill", "ready_indicator" };
    }
    if (!s.kills_valid || s.kills < 0 || s.total <= 0 || s.kills > s.total) {
        return { "refresh", "progress_unverified" };
    }
    if (s.cause == "timed_retreat" || s.cause == "script_retreat") {
        if (s.unit == "维什戴尔") {
            return { "review_retreat", "core_damage" };
        }
        if (!s.cost_valid || s.available == 0) {
            return { "review_retreat", "no_confirmed_backup" };
        }
        // A ready card alone does not prove coverage or a legal replacement tile.
        return { "review_retreat", "coverage_unverified" };
    }
    return { "refresh", "unknown_action" };
}
} // namespace autostory
