#include "Observer.hpp"
#include "Config/Miscellaneous/TilePack.h"
#include "Vision/Battle/BattlefieldMatcher.h"
#include <set>

#ifndef _DEBUG
#error This offline test must not be shipped
#endif

// Use the actual per-frame session, including the fresh-frame and stop checks.
// Only the HUD pixels are recorded. No controller or live unit data is used.
extern "C" __declspec(dllexport) int AutoStoryOpeningReplay(
    const unsigned char* pixels, int size, int scenario)
{
    if (!pixels || size != 1280 * 720 * 3 || scenario < 0 || scenario > 27) { return -1; }
    using namespace asst::battle;
    using asst::Point;
    using autostory::Session;
    using Clock = std::chrono::steady_clock;
    struct Plan {
        std::string oper_name;
        Role role;
        Point placed;
        DeployDirection direction;
        int rank;
    };
    const Point high { 4, 4 }, front { 3, 5 };
    const OperNameTag ew { Role::Sniper, "维什戴尔" };
    std::map<Point, OperNameTag> tiles;
    std::map<OperNameTag, Point> field;
    std::set<Point> blocked;
    std::vector<DeploymentOper> cards(2);
    cards[0].name = ew.name;
    cards[0].role = Role::Sniper;
    cards[0].available = false;
    cards[1].name = "斑点";
    cards[1].role = Role::Tank;
    cards[1].available = true;
    cv::Mat frame(720, 1280, CV_8UC3);
    std::memcpy(frame.data, pixels, size);
    Session session(scenario == 1 ? "BlackFlow" : "Sami", scenario == 2 ? "禁区" : "还之彼身");
    if (scenario == 3) {
        session.observe(frame, Clock::now());
        Session::attempt("deploy", "芬", 2, 2, false, [] { return false; });
    }
    int checks = 0, changes = 0;
    for (int i = 0; i < 4; ++i) {
        std::vector<Plan> plans {
            { "维什戴尔", Role::Sniper, high, DeployDirection::Left, 4 },
            { "圣聆初雪", Role::Support, high, DeployDirection::Left, 8 },
            { "斑点", Role::Tank, front, DeployDirection::Right, 9 }
        };
        auto hand = cards;
        const int test = i == 1 ? scenario : 0;
        if (scenario == 4) { plans.front().oper_name = "芬"; }
        if (test == 5) { hand.front().available = true; }
        if (test == 6) { hand[1].available = false; }
        if (test == 7) { hand.front().cooling = true; }
        if (test == 8) { tiles[high] = ew; }
        if (test == 9) { field[ew] = high; }
        if (test == 10) { blocked.emplace(front); }
        if (test == 11) { hand.push_back(cards[1]); }
        if (test == 12) { plans.back().rank = 10; }
        if (test == 13) { plans.front().direction = DeployDirection::Right; }
        if (test == 14) { hand.front().role = Role::Medic; }
        if (test == 15) { hand.back().cost = 18; }
        if (test == 16) { session.observe(frame, Clock::now()); }
        if (test == 17) { plans.pop_back(); }
        if (test == 18) { hand.front().cost = 15; }
        if (test == 19) { plans[1].placed = front; }
        if (i) { std::this_thread::sleep_for(std::chrono::milliseconds(2)); }
        session.observe(frame, Clock::now() - std::chrono::milliseconds(test == 20 ? 800 : 0));
        Session::state(test != 21, test != 22, test == 23 ? 1 : 0, test == 24 ? 19 : 18,
                       test == 25 ? 15 : 16, test == 26 ? 0 : 1);
        bool wait = Session::reorder(plans, hand, tiles, field, blocked, [&] { return test == 27; });
        if (wait != Session::spent()) { return -2; }
        checks += wait;
        if (plans.front().oper_name == "斑点") {
            if (i != 1 || wait || plans[1].oper_name != ew.name || plans[2].rank != 8) { return -3; }
            ++changes;
            Session::attempt("deploy", "斑点", 3, 5, false, [] { return true; });
        }
    }
    if (!scenario && changes) { session.finish(); }
    return checks * 10 + changes;
}

// The HUD pixels are real. The hand, tile state and second reading are
// constructed inputs, never represented as observations of the lost battle.
extern "C" __declspec(dllexport) int AutoStoryReliefReplay(
    const unsigned char* pixels, int size, int scenario)
{
    if (!pixels || size != 1280 * 720 * 3 || scenario < 0 || scenario > 23) {
        return -1;
    }
    using namespace asst::battle;
    using asst::Point;
    using autostory::Session;
    using Clock = std::chrono::steady_clock;
    struct Plan {
        std::string oper_name;
        Role role;
        Point placed;
        DeployDirection direction = DeployDirection::Left;
        int rank;
    };
    const Point front { 9, 4 }, backup { 8, 4 }, high { 7, 1 };
    const OperNameTag ew { Role::Sniper, "维什戴尔" };
    const std::vector<Plan> base {
        { "香草", Role::Pioneer, front, DeployDirection::Left, 4 },
        { "月见夜", Role::Warrior, front, DeployDirection::Left, 5 },
        { "斑点", Role::Tank, backup, DeployDirection::Left, 11 }
    };
    std::map<Point, OperNameTag> tiles { { high, ew } };
    std::map<OperNameTag, Point> field { { ew, high } };
    std::set<Point> blocked;
    std::vector<DeploymentOper> cards;
    for (const auto& name : { "芬", "香草", "斑点" }) {
        auto& card = cards.emplace_back();
        card.name = name;
        card.role = card.name == "斑点" ? Role::Tank : Role::Pioneer;
        card.cooling = card.name == "芬";
        card.available = !card.cooling;
    }
    cv::Mat frame(720, 1280, CV_8UC3);
    std::memcpy(frame.data, pixels, size);
    Session session(scenario == 1 ? "BlackFlow" : "Sami", scenario == 2 ? "苔手" : "饥渴祭坛");
    session.observe(frame, Clock::now());
    Session::state(true, true, 0, 34, 14, 3);
    Session::attempt("deploy", "芬", 9, 4, false, [&] { return scenario != 3; });
    session.observe(frame, Clock::now());
    Session::state(true, true, 0, 34, 24, 6);
    Session::attempt("deploy", "维什戴尔", 7, 1, false, [&] { return scenario != 4; });
    int holds = 0, swaps = 0;
    for (int i = 0; i < 3; ++i) {
        auto plans = base;
        const bool change = i == 1;
        if (change && scenario == 5) { cards[0].cooling = false; }
        if (change && scenario == 6) { cards[2].available = false; }
        if (change && scenario == 7) { tiles[backup] = ew; }
        if (change && scenario == 8) { blocked.emplace(backup); }
        if (change && scenario == 9) { field.clear(); }
        if (change && scenario == 10) { plans[2].direction = DeployDirection::Up; }
        if (change && scenario == 11) { cards.push_back(cards[2]); }
        if (change && scenario == 12) { plans.pop_back(); }
        if (change && scenario == 13) { plans.front().rank = 1; }
        if (change && scenario == 14) { session.observe(frame, Clock::now()); }
        if (change && scenario == 15) { cards[2].cost = 16; }
        if (change && scenario == 16) { cards[2].role = Role::Medic; }
        if (i) { std::this_thread::sleep_for(std::chrono::milliseconds(2)); }
        session.observe(frame, Clock::now() - std::chrono::milliseconds(change && scenario == 17 ? 800 : 0));
        Session::state(!(change && scenario == 18), !(change && scenario == 19),
                       change && scenario == 20 ? 4 : 1, change && scenario == 21 ? 35 : 34,
                       change && scenario == 22 ? 14 : 15, 3);
        bool hold = Session::reorder(plans, cards, tiles, field, blocked, [&] { return change && scenario == 23; });
        if (hold != Session::spent()) { return -2; }
        holds += hold;
        if (plans.front().oper_name == "斑点") {
            if (!change || hold || plans[1].oper_name != "香草" || plans[2].oper_name != "月见夜") {
                return -3;
            }
            ++swaps;
            Session::attempt("deploy", "斑点", 8, 4, false, [] { return true; });
        }
    }
    if (scenario == 0 && swaps) { session.finish(); }
    return holds * 10 + swaps;
}

extern "C" __declspec(dllexport) int AutoStoryPauseFrame(const unsigned char* pixels, int size)
{
    if (!pixels || size != 1280 * 720 * 3) {
        return -1;
    }
    try {
        cv::Mat image(720, 1280, CV_8UC3);
        std::memcpy(image.data, pixels, size);
        return static_cast<int>(autostory::battle_screen(image));
    }
    catch (...) {
        return -2;
    }
}

extern "C" __declspec(dllexport) int AutoStoryPauseSequence(
    const int* frames, int size, int owned, int stop_at, int accepted)
{
    if (!frames || size < 1 || size > 12) {
        return -1;
    }
    int reads = 0, clicks = 0;
    const auto result = autostory::resume_skill(
        owned != 0,
        [&] { return static_cast<autostory::Screen>(frames[std::min(reads++, size - 1)]); },
        [&] { return stop_at >= 0 && reads >= stop_at; },
        [&] { ++clicks; return accepted != 0; });
    return result.frames == reads && result.clicks == clicks ? clicks * 100 + reads : -2;
}

// Normal (unselected) camera only. The caller must reject shifted frames.
extern "C" __declspec(dllexport) int AutoStoryTile(const char* stage, int x, int y, int* point)
{
    if (!stage || !*stage || !point) {
        return 0;
    }
    try {
        const auto tiles = asst::TilePack::calc(std::string(stage));
        const auto it = tiles.normal_tile_info.find({ x, y });
        if (it == tiles.normal_tile_info.end()) {
            return 0;
        }
        point[0] = it->second.pos.x;
        point[1] = it->second.pos.y;
        return 1;
    }
    catch (...) {
        return 0;
    }
}

// Offline snapshot only. No historical cache, inferred names or input helper.
// Header: kills, total, DP, pause control visible. Rows: class, DP, ready, cooling, x.
extern "C" __declspec(dllexport) int AutoStoryOpening(
    const unsigned char* pixels, int size, int* values, int capacity)
{
    if (!pixels || size != 1280 * 720 * 3 || !values || capacity < 4) {
        return -1;
    }
    try {
        cv::Mat frame(720, 1280, CV_8UC3);
        std::memcpy(frame.data, pixels, size);
        using Matcher = asst::BattlefieldMatcher;
        Matcher match(frame);
        match.set_object_of_interest({ .deployment = true, .kills = true, .costs = true, .oper_cost = true });
        const auto result = match.analyze();
        if (!result || result->kills.status != Matcher::Success || result->costs.status != Matcher::Success
            || result->deployment.empty()) {
            return 0;
        }
        if (result->deployment.size() > static_cast<size_t>((capacity - 4) / 5)) {
            return -2;
        }
        values[0] = result->kills.value.first;
        values[1] = result->kills.value.second;
        values[2] = result->costs.value;
        values[3] = result->pause_button;
        int n = 4;
        for (const auto& card : result->deployment) {
            values[n++] = static_cast<int>(card.role);
            values[n++] = card.cost;
            values[n++] = card.available;
            values[n++] = card.cooling;
            values[n++] = card.rect.x;
        }
        return n;
    }
    catch (...) {
        return -3;
    }
}

// No Assistant, Controller, device access or real input. Use the native matcher and
// logger from the exact Debug target and a stub for the MAA input primitive.
extern "C" __declspec(dllexport) int AutoStoryReplay(const unsigned char* pixels, int size, int scenario)
{
    if (!pixels || size != 1280 * 720 * 3) {
        return -1;
    }
    const auto start = std::chrono::steady_clock::now();
    cv::Mat frame(720, 1280, CV_8UC3);
    std::memcpy(frame.data, pixels, size);
    asst::BattlefieldMatcher match(frame);
    match.set_object_of_interest({ .kills = true });
    const auto result = match.analyze();
    if (!result || result->kills.status != asst::BattlefieldMatcher::MatchStatus::Success) {
        return 0;
    }
    const auto [count, total] = result->kills.value;
    if (!scenario) {
        return -2;
    }
    using autostory::Session;
    Session session(scenario == 1 ? "Sami" : "BlackFlow", "offline");
    session.observe(frame, start);
    Session::state(true, false, count, total, 0, 0);
    int calls = 0;
    const auto ok = Session::attempt(
        scenario == 1 ? "script_retreat" : "timeout_retreat",
        "维什戴尔", 5, 4, true, [&] { return ++calls == 1; });
    if (Session::spent()) {
        return -4;
    }
    const auto failed = Session::attempt("skill", "维什戴尔", 5, 4, true, [&] { return ++calls == 1; });
    if (!Session::spent()) {
        return -5;
    }
    session.observe(frame, std::chrono::steady_clock::now());
    if (Session::spent() || !Session::refresh_after_skill() ||
        Session::allow_skill("维什戴尔", 5, 4, true) || !Session::allow_skill("斑点", 4, 5, true)) {
        return -6;
    }
    session.observe(frame, std::chrono::steady_clock::now());
    if (Session::refresh_after_skill()) { return -7; }
    session.finish();
    if (!ok || failed || calls != 2) {
        return -3;
    }
    return total * 1000 + count;
}
