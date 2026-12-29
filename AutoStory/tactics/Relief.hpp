#pragma once

#include "Common/AsstBattleDef.h"
#include <algorithm>
#include <map>
#include <string_view>
#include <vector>

namespace autostory
{
// One bounded experiment. Never invent a tile, change a direction or bypass
// a waiting command unrelated to the observed collapse.
class Relief
{
    using Role = asst::battle::Role;
    using Direction = asst::battle::DeployDirection;
    using Tag = asst::battle::OperNameTag;
    using Point = asst::Point;
    int step = 0;
    int pending = 0;
    long long since = 0;
    int first_kills = 0;

public:
    enum class Result { Original, Refresh, Promote };

    void returned(std::string_view cause, std::string_view unit, int x, int y, bool ok)
    {
        if (cause == "skill") {
            return;
        }
        if (cause == "deploy" && ok && step == 0 && unit == "芬" && x == 9 && y == 4) {
            step = 1;
        }
        else if (cause == "deploy" && ok && step == 1 && unit == "维什戴尔" && x == 7 && y == 1) {
            step = 2;
        }
        else {
            step = -1;
        }
    }

    template <class Plans, class Blacklist, class Live>
    Result choose(std::string_view theme, std::string_view stage, int frame, int kills, int total, int dp,
                  Plans& plans, const std::vector<asst::battle::DeploymentOper>& cards,
                  const std::map<Point, Tag>& tiles, const std::map<Tag, Point>& field,
                  const Blacklist& blocked, Live live)
    {
        if (step != 2 || theme != "Sami" || stage != "饥渴祭坛") {
            return Result::Original;
        }
        // After one deferred frame, abandon the experiment even if the next
        // reading is inconsistent. Never start another wait in this battle.
        if (pending) {
            step = -1;
            if (frame != pending + 1 || kills < first_kills) {
                return Result::Original;
            }
        }
        const Point front { 9, 4 }, backup { 8, 4 }, high { 7, 1 };
        const Tag core { Role::Sniper, "维什戴尔" };
        if (frame < 1 || total != 34 || kills < 0 || kills > 3 || dp < 15 || dp > 99 ||
            blocked.contains(front) || blocked.contains(backup) || tiles.contains(front) || tiles.contains(backup) ||
            !tiles.contains(high) || tiles.at(high) != core || !field.contains(core) || field.at(core) != high ||
            std::ranges::any_of(field, [&](const auto& pair) {
                return pair.second == front || pair.second == backup || pair.first.name == "芬" ||
                       pair.first.name == "香草" || pair.first.name == "斑点";
            })) {
            return Result::Original;
        }
        const auto has_card = [&](Role role, std::string_view name, bool cooling) {
            const auto same = [&](const auto& card) { return card.name == name; };
            auto it = std::ranges::find_if(cards, same);
            return it != cards.end() && std::ranges::count_if(cards, same) == 1 &&
                   it->role == role && it->cooling == cooling && it->available != cooling &&
                   (cooling || it->cost == 0 || (it->cost > 0 && it->cost <= dp));
        };
        if (!has_card(Role::Pioneer, "芬", true) || !has_card(Role::Pioneer, "香草", false) ||
            !has_card(Role::Tank, "斑点", false) ||
            std::ranges::any_of(cards, [](const auto& c) { return c.name == "维什戴尔"; })) {
            return Result::Original;
        }
        auto first = std::ranges::find_if(plans, [&](const auto& p) {
            return !tiles.contains(p.placed) && !blocked.contains(p.placed);
        });
        if (first == plans.end() || first->oper_name != "香草" || first->role != Role::Pioneer ||
            first->placed != front || first->direction != Direction::Left || first->rank != 4) {
            return Result::Original;
        }
        auto tank = std::find_if(first + 1, plans.end(), [&](const auto& p) {
            return p.oper_name == "斑点" && p.role == Role::Tank && p.placed == backup &&
                   p.direction == Direction::Left && p.rank == 11;
        });
        if (tank == plans.end()) {
            return Result::Original;
        }
        const auto now = live();
        if (now < 0) {
            return Result::Original;
        }
        if (!pending) {
            pending = frame;
            first_kills = kills;
            since = now;
            return Result::Refresh;
        }
        if (now <= since || now - since > 1000) {
            return Result::Original;
        }
        std::rotate(first, tank, tank + 1);
        return Result::Promote;
    }
};
} // namespace autostory
