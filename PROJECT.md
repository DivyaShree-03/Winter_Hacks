# Pala — Project contract
Version 3.0 (draft for owner review), 17 December 2026.

## Mission
Help a mustard farmer in Rajasthan understand whether the coming night presents frost risk early enough to seek appropriate local advice and prepare. Deliver a concise decision-support message rather than a weather dashboard.

## Event and delivery
- Winter Hacks, 17–20 December 2026, starting 08:00 IST on 17 December; official deadline end of 20 December IST.
- Solo participant; internal submission target 20:00 IST on 20 December.
- Primary demo: one working AWS-triggered forecast-to-decision-to-Telegram path plus mobile web view, a truthful replay and failure handling.
- Repository: https://github.com/DivyaShree-03/Winter_Hacks
- Public repo, under-three-minute YouTube demo and short writeup. Disclose AI coding tools and third-party code/data. Work only during event; do not fabricate or rewrite commit timestamps.

## Scope proposed for approval
Mustard-first pilot, with location selection across six demonstration locations. This narrows the PDF's broader crop coverage for solo feasibility; it is not evidence of an actual farmer deployment. Confirm before implementing crop-specific advice.
Locations: Fatehpur (Sikar), Harsawa Bara (Sikar), Bharatpur, Churu, Jhunjhunu, Nagaur. The location labels are demonstration points, not verified farm plots. Do not imply the weather grid resolves individual farms.

## Core workflow
1. At 09:00 IST, obtain hourly forecasts for the upcoming night from available weather models.
2. Extract matching nocturnal features, make an explainable provisional frost-risk assessment, and record uncertainty and source freshness.
3. Show the same decision on the web and notify consenting test subscribers on Telegram only when the configured high-risk rule is satisfied. No new notification when data is invalid or materially uncertain.
4. Demonstrate normal, high-risk, disagreement and unavailable states; use a separately labelled replay if live weather is warm.

## MVP success
- At least one real Open-Meteo request recorded with provenance.
- Six location cards where data exists, explicit unavailable status otherwise.
- One real deployed AWS run writes a decision and one real Telegram test message is received.
- A repeated run does not knowingly resend a successful delivery; ambiguous send outcome is held for review.
- Automated checks in TEST.md pass. Claims about forecast accuracy require time-aligned validation against observed data.
- The demo explicitly distinguishes LIVE, REPLAY and TEST. No fabricated observations, message timestamps, users or yields.

## Non-goals
No nationwide rollout, payment, app store, mandatory LLM, medical/chemical recommendations, yield-loss savings claims, or farm-specific irrigation instructions without local agronomy validation. No production launch to farmers during the hackathon without explicit review/consent. Optional feedback and a longer night strip only after the MVP passes.

## Product wording
Never assert frost is certain based on this heuristic. For high risk: "Elevated frost risk tonight in [location]. Check your local agricultural advisory and prepare accordingly." For low risk: "Lower frost risk in the available forecast; conditions can change." For uncertainty: "Forecasts disagree; check official local guidance." Risk scores are not probabilities. Any irrigation guidance must be crop/stage/soil-appropriate, cited and reviewed by a qualified local source before release.
