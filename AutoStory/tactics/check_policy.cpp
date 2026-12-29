#include "Decision.hpp"
#include <cassert>
#include <iostream>
#include <string>

#ifdef NDEBUG
#error Keep assertions enabled for this executable
#endif

int main(int argc, char** argv)
{
    using namespace autostory;
    using namespace std::literals;
    SkillPacing paced;
    assert(paced.allow("梅尔", 6, 1, true, 1, 1000));
    paced.returned("梅尔", 6, 1, 2800);
    assert(!paced.allow("梅尔", 6, 1, true, 2, 3000));
    assert(paced.allow("维什戴尔", 4, 4, true, 2, 3000));
    assert(paced.allow("梅尔", 7, 1, true, 2, 3000));
    assert(!paced.allow("梅尔", 6, 1, true, 3, 4799));
    assert(paced.allow("梅尔", 6, 1, true, 4, 4800));
    paced.returned("梅尔", 6, 1, 6500);
    assert(!paced.allow("梅尔", 6, 1, false, 5, 6600));
    assert(!paced.allow("梅尔", 6, 1, true, 6, 6700));
    assert(!paced.allow("梅尔", 6, 1, true, 7, 12499));
    assert(paced.allow("梅尔", 6, 1, true, 8, 12500));
    paced.returned("梅尔", 6, 1, 14400);
    assert(!paced.allow("梅尔", 6, 1, true, 9, 29399));
    assert(paced.allow("梅尔", 6, 1, true, 10, 29400));
    paced.returned("梅尔", 6, 1, 31200);
    assert(!paced.allow("梅尔", 6, 1, true, 11, 61199));
    assert(paced.allow("梅尔", 6, 1, true, 12, 61200));
    paced.returned("梅尔", 6, 1, 63000);
    assert(!paced.allow("梅尔", 6, 1, false, 13, 64000));
    assert(!paced.allow("梅尔", 6, 1, false, 15, 65000));
    assert(!paced.allow("梅尔", 6, 1, false, 16, 65100));
    assert(paced.allow("梅尔", 6, 1, true, 17, 65200));
    paced.returned("梅尔", 6, 1, 67000);
    paced.deployed("梅尔");
    assert(paced.allow("梅尔", 6, 1, true, 18, 67100));
    assert(!paced.allow("梅尔", 6, 1, false, 19, 67200));
    FinishWindow window;
    window.observe(true, 0, 0, 0);
    assert(!window.quiet(0));
    window.observe(true, 55, 56, 100);
    assert(!window.quiet(100));
    window.observe(true, 56, 56, 200);
    assert(window.quiet(200) && window.quiet(404) && window.quiet(2115));
    window.observe(true, 56, 56, 2700);
    assert(window.quiet(2799) && !window.quiet(2800));
    window.observe(true, 56, 56, 3000);
    assert(!window.quiet(3000));
    FinishWindow changed;
    changed.observe(true, 3, 5, 10);
    changed.observe(true, 6, 6, 20);
    assert(!changed.quiet(20));
    changed.observe(true, 6, 6, 30);
    assert(changed.quiet(30));
    changed.observe(false, 6, 6, 40);
    assert(!changed.quiet(40));
    changed.observe(true, 4, 6, 50);
    assert(!changed.quiet(50));
    Situation ew { "script_retreat", "维什戴尔", true, true, true, true, 14, 19, 2 };
    assert(assess(ew).reason == "core_damage"sv);
    ew.identity_matches = false;
    assert(assess(ew).reason == "ambiguous_occupant"sv);
    ew.identity_matches = true;
    ew.observed_after_input = false;
    assert(assess(ew).reason == "action_since_frame"sv);
    ew.observed_after_input = true;
    ew.kills_valid = false;
    assert(assess(ew).reason == "progress_unverified"sv);
    ew.kills_valid = true;
    ew.total = 12;
    assert(assess(ew).action == "refresh"sv);
    ew.cause = "skill";
    assert(assess(ew).action == "consider_skill"sv);
    ew.cause = "deploy";
    ew.available = 0;
    assert(assess(ew).action == "refresh"sv);
    ew.available = 1;
    assert(assess(ew).action == "consider_deploy"sv);
    for (auto cause : { "timeout_exit", "timeout_retreat" }) {
        assert(assess({ cause, "" }).action == "review_stall"sv);
    }
    if (argc == 2 && argv[1] == "--pacing"sv) {
        SkillPacing replay;
        long long start_ms, end_ms;
        int frame, x, y;
        std::string name;
        while (std::cin >> frame >> start_ms >> end_ms >> name >> x >> y) {
            assert(start_ms <= end_ms);
            bool accepted = replay.allow(name, x, y, true, frame, start_ms);
            if (accepted) { replay.returned(name, x, y, end_ms); }
            std::cout << frame << " " << accepted << "\n";
        }
        return 0;
    }
    std::string cause, unit;
    int kills, total;
    while (std::cin >> cause >> unit >> kills >> total) {
        const auto advice = assess({ cause, unit, true, true, true, false, kills, total, 0 });
        std::cout << advice.action << " " << advice.reason << "\n";
    }
}
