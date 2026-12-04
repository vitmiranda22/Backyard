---
pcc: 1
kind: product
summary: AI-narrated walking tours anywhere in the world; every ~150 m zone gets a generated story read aloud, and finished tours can be published as re-walkable Routes.
status: active
updated: 2026-12-01
components:
  - path: backend
    role: FastAPI backend with all the logic (narration pipeline over ~34 data sources, TTS, audio storage, caching, auth validation)
  - path: mobile
    role: Expo / React Native app (map, audio player, mood picker, tours and Routes UI); thin client
  - path: marketing
    role: Marketing site (backyardexplorer.org); plain HTML pages in marketing/site served by a small FastAPI app in marketing/server (Render web service "backyard-marketing") that adds Markdown/JSON content negotiation for AI agents
  - path: docs
    role: Setup guide, launch checklist, store listing, press kit, blueprint
providers:
  - name: Render
    use: hosts both services from render.yaml, the backend API ("backyard-api", Docker) and the marketing site ("backyard-marketing", Python)
  - name: Expo EAS
    use: app builds and OTA updates (channel "production")
  - name: Cloudflare R2
    use: stores generated narration audio
  - name: Supabase
    use: Postgres database and auth
  - name: RevenueCat
    use: in-app subscriptions
  - name: Sentry
    use: error reporting
apis:
  - name: OpenAI
    use: narration generation (GPT-4.1-mini) with web search; story fact-check reviewers (gpt-5-mini, gpt-5) in backend/scripts/review_tours.py
  - name: Google Street View
    use: street-level photo of each narrated spot
  - name: Google Cloud TTS
    use: narration voice
  - name: ElevenLabs
    use: mood preview samples before a tour, not per-stop narration (ELEVENLABS_API_KEY, ELEVENLABS_VOICE_ID)
  - name: TMDB
    use: film and TV locations (TMDB_API_KEY)
  - name: Europeana
    use: cultural heritage data (EUROPEANA_API_KEY)
  - name: GeoNames
    use: place data (GEONAMES_USERNAME)
databases:
  - name: Supabase Postgres
    use: users, tours, routes
environments:
  - name: production
    url: https://backyardexplorer.org
run:
  - "backend: uvicorn app.main:app --reload"
  - "mobile: npx expo start"
  - "marketing: uvicorn app:app --reload (from marketing/server)"
tools:
  - name: Python
    type: runtime
    what: "programming language"
    use: "backend and marketing server"
  - name: FastAPI
    type: framework
    what: "Python web framework"
    use: "backend API and marketing site server"
  - name: Uvicorn
    type: runtime
    what: "ASGI server"
    use: "runs both FastAPI apps"
  - name: Pydantic
    type: library
    what: "data validation library"
    use: "request/response models and settings"
  - name: pytest
    type: dev_tool
    what: "Python test runner"
    use: "backend and marketing server tests"
  - name: Docker
    type: runtime
    what: "container runtime"
    use: "packages the backend for Render"
  - name: Node.js
    type: runtime
    what: "JavaScript runtime"
    use: "mobile tooling (Expo CLI, Jest, EAS CLI)"
  - name: npm
    type: dev_tool
    what: "Node package manager"
    use: "mobile dependencies"
  - name: TypeScript
    type: dev_tool
    what: "typed JavaScript"
    use: "mobile app code"
  - name: React
    type: library
    what: "UI library"
    use: "mobile app UI"
  - name: React Native
    type: framework
    what: "native mobile UI framework"
    use: "the iOS and Android app"
  - name: Expo
    type: framework
    what: "React Native toolchain and SDK"
    use: "app runtime, splash, notifications, location"
  - name: Expo EAS
    type: hosting
    what: "Expo build and update service"
    use: "native builds and OTA updates (channel production)"
  - name: Expo Push Notifications
    type: library
    what: "expo-notifications module"
    use: "local on-device reminder for an unfinished tour (no push tokens)"
  - name: Jest
    type: dev_tool
    what: "JavaScript test runner"
    use: "mobile tests"
  - name: GitHub Actions
    type: dev_tool
    what: "CI workflows"
    use: "scheduled expired-cache cleanup (cleanup-cache.yml)"
  - name: Render
    type: hosting
    what: "app hosting"
    use: "backyard-api and backyard-marketing, auto-deploy on push"
  - name: Supabase
    type: hosting
    what: "Postgres + auth platform"
    use: "sign-in (email, Apple, Google) and the database"
  - name: Supabase Postgres
    type: database
    what: "Postgres database"
    use: "users, tours, routes, narration and zone caches"
  - name: Cloudflare R2
    type: hosting
    what: "S3-compatible object storage"
    use: "narration audio and photos"
  - name: AWS
    type: library
    what: "boto3 S3 client"
    use: "talks to Cloudflare R2 through its S3 API"
  - name: OpenAI
    type: ai_model
    what: "GPT-4.1-mini / GPT-4.1, plus gpt-5-mini / gpt-5, via the Responses API"
    use: "writes each narration, with web search; gpt-5-mini and gpt-5 fact-check stories in scripts/review_tours.py"
  - name: Google Cloud
    type: api
    what: "Google Cloud APIs"
    use: "TTS, Street View and Knowledge Graph lookups"
  - name: Google Cloud TTS
    type: api
    what: "text-to-speech"
    use: "narration audio (Journey voices for premium, Standard for free)"
  - name: Google Street View
    type: api
    what: "street-level imagery"
    use: "the photo for each narrated stop"
  - name: Google Maps
    type: library
    what: "map SDK via react-native-maps"
    use: "the in-app map"
  - name: ElevenLabs
    type: api
    what: "text-to-speech"
    use: "mood preview samples before a tour (never per-stop narration)"
  - name: TMDB
    type: api
    what: "movie database"
    use: "film and TV locations near a stop"
  - name: Europeana
    type: api
    what: "European cultural heritage data"
    use: "museum and heritage facts"
  - name: GeoNames
    type: api
    what: "geographic database"
    use: "nearby place data"
  - name: RevenueCat
    type: api
    what: "in-app subscription service"
    use: "premium subscriptions"
  - name: Sentry
    type: api
    what: "error reporting"
    use: "app and backend crash reports"
ideas: []
tasks:
  - title: Fresh Android production build (.aab)
    description: The build in EAS predates the location-permission fix and the Bosco/bug-fix work (docs/LAUNCH_CHECKLIST.md).
    priority: high
  - title: Google Play closed test with 12 testers
    description: Required for new personal Play accounts before production access (docs/LAUNCH_CHECKLIST.md).
    priority: high
  - title: Submit Android build to Play Console
    description: Blocked on Play Console identity verification and the closed test (docs/LAUNCH_CHECKLIST.md).
    priority: medium
  - title: Capture store screenshots
    description: Needs a real device with a build installed (docs/LAUNCH_CHECKLIST.md).
    priority: medium
  - title: Fill Play Data Safety form and iOS privacy label
    description: Must match the privacy policy's real third-party disclosures (docs/LAUNCH_CHECKLIST.md).
    priority: medium
  - title: Android entitlements in RevenueCat
    description: REVENUECAT_ANDROID_API_KEY still blank; blocked on Play Console verification (docs/LAUNCH_CHECKLIST.md).
    priority: low
  - title: Go deeper (multi-chapter stories at rich places)
    description: Premium opt-in 4-chapter story about one place, offered when zone data is rich. POST /api/deep-dive/outline and /chapter, DeepDiveSheet on the walking card. Built and tested; needs a real-device walk, then OTA.
    priority: medium
    stage: testing
  - title: "Fix false claims in the story \"Sumida Park, Asakusa, on the \\\"Asakusa Unfiltered\\\" walk in Tokyo\""
    description: "Corrected the wrong facts in this story on the tester walk and its copy, and re-recorded its audio (2026-12-01)."
    priority: medium
    stage: testing
    status: done
  - title: "Fix false claims in the story on its app-story-asakusa-shrine-tokyo.png screen"
    description: "Corrected the wrong facts in this story on the tester walk and its copy, and re-recorded its audio (2026-12-01)."
    priority: medium
    stage: testing
    status: done
  - title: "Fix false claims in the story on its app-story-birdcage-walk-st-james-park-london.png screen"
    description: "Corrected the wrong facts in this story on the tester walk and its copy, and re-recorded its audio (2026-12-01)."
    priority: medium
    stage: testing
    status: done
  - title: "Fix false claims in the story on its app-story-bowling-green-new-york.png screen"
    description: "Corrected the wrong facts in this story on the tester walk and its copy, and re-recorded its audio (2026-12-01)."
    priority: medium
    stage: testing
    status: done
  - title: "Fix false claims in the story on its app-story-bridge-street-westminster-london.png screen"
    description: "Corrected the wrong facts in this story on the tester walk and its copy, and re-recorded its audio (2026-12-01)."
    priority: medium
    stage: testing
    status: done
  - title: "Fix false claims in the story on its app-story-broad-sanctuary-westminster-london.png screen"
    description: "Corrected the wrong facts in this story on the tester walk and its copy, and re-recorded its audio (2026-12-01)."
    priority: medium
    stage: testing
    status: done
  - title: "Fix false claims in the story on its app-story-rue-de-la-bucherie-paris.png screen"
    description: "Corrected the wrong facts in this story on the tester walk and its copy, and re-recorded its audio (2026-12-01)."
    priority: medium
    stage: testing
    status: done
  - title: "Fix false claims in the story on its app-story-via-di-san-gregorio-rome.png screen"
    description: "Corrected the wrong facts in this story on the tester walk and its copy, and re-recorded its audio (2026-12-01)."
    priority: medium
    stage: testing
    status: done
  - title: "Fix false claims in the story \"Broad Sanctuary, Westminster, on the \\\"Westminster's Dark Corners\\\" walk in London\""
    description: "Corrected the wrong facts in this story on the tester walk and its copy, and re-recorded its audio (2026-12-01)."
    priority: medium
    stage: testing
    status: done
  - title: "Fix false claims in the story at Broad Sanctuary, Westminster, on the \"Westminster's Dark Corners\" walk in London"
    description: "Corrected the wrong facts in this story on the tester walk and its copy, and re-recorded its audio (2026-12-01)."
    priority: medium
    stage: testing
    status: done
  - title: "Fix false claims in the story at City Hall Park, Civic Center, on the \"How Lower Manhattan Works\" walk in New York"
    description: "Corrected the wrong facts in this story on the tester walk and its copy, and re-recorded its audio (2026-12-01)."
    priority: medium
    stage: testing
    status: done
  - title: "Fix false claims in the story at Via di San Gregorio, Celio, on the \"Ancient Rome Up Close\" walk in Rome"
    description: "Corrected the wrong facts in this story on the tester walk and its copy, and re-recorded its audio (2026-12-01)."
    priority: medium
    stage: testing
    status: done
  - title: "Automatic story reviewers"
    description: "backend/scripts/review_tours.py fact-checks stories claim by claim with web search (gpt-5-mini, second opinion gpt-5), plus a whole-walk review. Calibrated on 10 stories with 17 known errors: ~80% caught per run. Next: score the current prompt on the 48 tester stops, then the prompt fixes."
    priority: high
    stage: validation
---

## How it works
The app sends GPS coordinates to the backend. For each ~150 m zone the backend gathers facts from city open data,
Wikipedia, OpenStreetMap, Wikidata and live web search, generates a narration with OpenAI in the chosen mode
(Time Machine, Hidden City, Dark Side, Behind the Scenes, Unfiltered), turns it into speech, stores the audio in
Cloudflare R2 and returns it with a Street View photo. Blocks in a tour build on each other. Published Routes replay
the original audio by GPS proximity, with no new generation cost.

## Current focus
Store launch (Android build, Play Console, screenshots, privacy forms) and sign-in reliability
(recent commits fix Sign in with Apple and revert a DOB check that broke Apple/Google sign-in).

## Known issues
Shipping to users: an OTA update needs the app fully closed and reopened twice before it shows (see CLAUDE.md).

_Created by Claude from the repo files (README, CLAUDE.md, render.yaml, docs/LAUNCH_CHECKLIST.md, scan results) on 2026-10-12. Check the provider list._
