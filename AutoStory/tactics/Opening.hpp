#pragma once

#include "Relief.hpp"

namespace autostory
{
// Only consider the original first action. No change to cost, tile, direction
// or task execution. One fresh confirmation at most, even on a failed check.
class Opening
{
    using Role = asst::battle::Role;
    using Direction = asst::battle::DeployDirection;
    using Point = asst::Point;
    int pending = 0;
    int previous_dp = 0;
    long long since = 0;

public:
    template <class Plans, class Cards, class Tiles, class Field, class Blacklist, class Live>
    Relief::Result choose(int frame, int kills, int total, int dp, Plans& plans, const Cards& cards,
                          const Tiles& tiles, const Field& field, const Blacklist& blocked, Live live)
    {
        using Result = Relief::Result;
        const int first = pending;
        if (first < 0) { return Result::Original; }
        if (first) {
            pending = -1;
            if (frame != first + 1 || dp < previous_dp) { return Result::Original; }
        }
        const Point high { 4, 4 }, front { 3, 5 };
        if (frame < 1 || kills != 0 || total != 18 || dp < 15 || dp > 99 ||
            !tiles.empty() || !field.empty() || blocked.contains(high) || blocked.contains(front) ||
            plans.size() < 2) {
            return Result::Original;
        }
        // A planned decoy, a different core or a changed script takes precedence.
        const auto& leader = plans.front();
        if (leader.oper_name != "维什戴尔" || leader.role != Role::Sniper || leader.rank != 4 ||
            leader.placed != high || leader.direction != Direction::Left) {
            return Result::Original;
        }
        const auto tank = std::find_if(plans.begin(), plans.end(),
            [&](const auto& p) { return p.placed == front; });
        if (tank == plans.end() || tank->rank != 9 || tank->role != Role::Tank ||
            tank->oper_name != "斑点" || tank->direction != Direction::Right) {
            return Result::Original;
        }
        const auto one = [&](std::string_view name, Role role, bool ready) {
            const auto match = [&](const auto& c) { return c.name == name; };
            auto it = std::ranges::find_if(cards, match);
            // MAA may omit individual costs (0). Trust availability only if the two
            // independent readings agree and no positive card cost contradicts them.
            return it != cards.end() && std::ranges::count_if(cards, match) == 1 &&
                   it->role == role && it->available == ready && !it->cooling &&
                   (it->cost == 0 || (it->cost > 0 && it->cost <= 99 && (it->cost <= dp) == ready));
        };
        if (!one("维什戴尔", Role::Sniper, false) || !one("斑点", Role::Tank, true) ||
            std::ranges::any_of(cards, [](const auto& c) { return c.cooling || c.name.empty(); })) {
            return Result::Original;
        }
        const auto now = live();
        if (now < 0) { return Result::Original; }
        if (!first) {
            pending = frame;
            previous_dp = dp;
            since = now;
            return Result::Refresh;
        }
        if (now <= since || now - since > 1000) { return Result::Original; }
        std::rotate(plans.begin(), tank, tank + 1);
        return Result::Promote;
    }
};
} // namespace autostory
