---
tags: [synced-episode-viewer]
max_turns: 40
timeout_seconds: 1200
allowed_tools: [Read, Glob, Grep, Skill, Write, Edit, Bash]
---

I have two short robot rollouts I want to compare side by side. Make me a little inspection page: both videos playing in sync with a height and a gripper lane under each, aligned at the moment each one first closes the gripper. Use synthetic data (generate 60 and 90 frames with the step number drawn on each frame, a height that goes down then up, and a gripper that closes two thirds of the way through). Put the site in ./site and tell me how to open it locally.
