#pragma once

#include "Vision/Matcher.h"
#include <array>
#include <opencv2/imgproc.hpp>

namespace autostory
{
enum class Screen { Unknown, Running, Paused };

// A triangle also appears during the opening animation. Require the central
// PAUSE lettering, a battle HUD marker and a correctly positioned triangle.
inline Screen battle_screen(const cv::Mat& image)
{
    if (image.cols != 1280 || image.rows != 720 || image.type() != CV_8UC3) {
        return Screen::Unknown;
    }
    const auto matches = [&](const char* name) {
        asst::Matcher matcher(image);
        matcher.set_task_info(name);
        return matcher.analyze().has_value();
    };
    if (!matches("BattleHpFlag") && !matches("BattleHpFlag2") && !matches("BattleKillsFlag")) {
        return Screen::Unknown;
    }
    if (matches("BattleOfficiallyBegin")) {
        return Screen::Running;
    }
    static const cv::Mat arrow = [] {
        cv::Mat mask(45, 49, CV_8UC1, cv::Scalar(0));
        const cv::Point points[] = { {6, 9}, {41, 23}, {13, 38} };
        cv::fillConvexPoly(mask, points, 3, cv::Scalar(255));
        return mask;
    }();
    cv::Mat button, result;
    cv::cvtColor(image(cv::Rect(1165, 17, 80, 72)), button, cv::COLOR_BGR2GRAY);
    cv::matchTemplate(button, arrow, result, cv::TM_CCOEFF_NORMED);
    double score = 0;
    cv::Point point;
    cv::minMaxLoc(result, nullptr, &score, nullptr, &point);
    if (!(score >= .88) || std::abs(point.x - 19) > 4 || std::abs(point.y - 13) > 4) {
        return Screen::Unknown;
    }
    // Compare six strokes against adjacent background, not absolute luminance.
    const cv::Rect strokes[] = { {500,310,5,45}, {618,301,4,40}, {660,301,4,39},
                                 {744,301,5,49}, {710,299,6,5}, {577,302,6,6} };
    int votes = 0;
    for (const auto& stroke : strokes) {
        const auto delta = cv::mean(image(stroke)) - cv::mean(image(stroke + cv::Point(14, 0)));
        votes += delta[0] + delta[1] + delta[2] > 135;
    }
    return votes >= 5 ? Screen::Paused : Screen::Unknown;
}

struct ResumeResult
{
    const char* status;
    int frames;
    int clicks;
};

// Only for a pause started by this skill call. An unacknowledged tap may
// already have reached Android, so no second input is ever dispatched.
template <typename Read, typename Stop, typename Click>
ResumeResult resume_skill(bool owned, Read read, Stop stop, Click click)
{
    if (!owned) {
        return { "not_owned", 0, 0 };
    }
    int streak = 0, clicks = 0;
    for (int i = 0; i < 6; ++i) {
        if (stop()) {
            return { "stopped", i, clicks };
        }
        const auto screen = read();
        if (stop()) {
            return { "stopped", i + 1, clicks };
        }
        if (screen == Screen::Running) {
            return { clicks ? "resumed" : "already_running", i + 1, clicks };
        }
        streak = screen == Screen::Paused ? streak + 1 : 0;
        if (!clicks && streak == 2 && i < 5) {
            if (stop()) {
                return { "stopped", i + 1, 0 };
            }
            clicks = 1;
            if (!click()) {
                return { "input_uncertain", i + 1, clicks };
            }
        }
    }
    return { clicks ? "resume_unverified" : "scene_unverified", 6, clicks };
}
} // namespace autostory
