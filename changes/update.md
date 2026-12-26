kind: new

`factory update <org>` runs newer code as the service: it tests the new copy first, watches it do real work, and puts the previous copy back by itself when the new one is not healthy.

`factory status` says how the last update stands, and answers in one line when the service's launchd file is damaged.
