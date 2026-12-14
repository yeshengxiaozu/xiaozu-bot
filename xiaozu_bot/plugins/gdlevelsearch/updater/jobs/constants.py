
# ------------------------------
# NLW 常量
# ------------------------------
NLW_ID = '1YxUE2kkvhT2E6AjnkvTf-o8iu_shSLbuFkEFcZOvieA'
NLW_REGULAR_LEVELS_NAME = "Tha Levles"
NLW_PENDING_LEVELS_NAME = "Pending Levles"
NLW_REGULAR_PLATFORMER_LEVELS_NAME = "Tha Plevles"
NLW_PENDING_PLATFORMER_LEVELS_NAME = "Plending Plevles"

FRUITY_LEVELS_NLW = {
    'Zur🅱️': 'Zurb',
    'Violently X𝕏': 'Violently X',
    '🎄 Shock Therapy 🎄': 'Shock Therapy',
    'Collect All Pets 🦝': 'Collect All Pets',
    'Virtual Stigmata 🌚': 'Virtual Stigmata',
    ' Dimensional Breaking': 'Dimensional Breaking',
    'Graphite Wordle': 'Graphite World',
    'Matilda tha Machine': 'Matilda the Machine',
    'Missing Benefi s': 'Missing Benefits',
    'troll levle': 'troll level',
    'gardening map': 'gardening map ',
    'Flying Maze': 'Floating Outskirts',
    'dickglark 3': 'nevermore',
    'SHATTER': 'SHATTER ',
    'Gloos \U0001f440': 'gloss',
    'super probably levle': 'super probably level',
    '\U0001f31a FURY TECH': 'FURY TECH',
    '\U0001f31d Technopunk': 'Technopunk',
    'Instinct (Krazyman50)': 'Instinct',
    # "Boogie!" dropped its "!"; the other two differ only by letter case.
    # None of them ever broke a lookup (boomlings and the local indexes compare
    # casefolded), but the snapshot now mirrors the Game, so the audit report
    # (scripts/audit_level_names.py) stays clean and can flag real regressions.
    'Sleepover II': 'Sleepover ii',
    'Welcome to GD News': 'Welcome To GD News',
    'Boogie!': 'Boogie',
}

MOONTHLIES_PREFIX = [
    "🌚 ",
    "🌝 "
]

FRUITY_CREATORS_NLW = {
    'Kapycta9️⃣9️⃣9️⃣': 'Kapycta999',
    'Meloo Meroo': 'Meroo',
    'Yoppe Looou & more': 'Looou & more',
    'ThePurgatory115 🤡': 'ThePurgatory',
    'AlrexX "& more"': 'AlrexX',
    '🅱️ONIC': 'VONIC',
    'The Joker (179114) & more': 'Joker179114 & more',
    'swoli & SportzCarz11': 'swoli',
    'KazaGD, no one else slayerkirb': 'KazaGD',
    's                                                          a  h     i      e     s                              a     m    g     l': 'shmigels',
    'handsomeorange "& more"': 'handsomeorange ',
    '"Cinny" & Renn241': 'Renn241',
    '"vaen" & Renn241': 'Renn241',
    'Swib (not SimpleFlips)': 'Swib',
    'Swib (again, not SimpleFlips)': 'Swib',
    'Blueskiii': 'Blueskii',
    'Zeroniumm': 'Zeronium',
    'Zeroniumm & more': 'Zeronium',
    'Andromidy': 'Andromity',
    'Emariiii': 'Emariii',
    ' G I & more': 'T G I',
    'shimigels': 'shmigels',
    'th4n1ma & more': 'the4n1ma',
    'ThePurgatory115': 'ThePurgatory',
    'iMinAY': 'MinAY',
    'notGed': 'notged25',
    'krenogd': 'kreno',
    'rynoxious & more': 'Rynoxiouss',
    '': '',
}

# ------------------------------
# HDS 常量
# ------------------------------
HDS_ID = '1M7C58CG_5cLGsJEXTLQBtO6nzbpA-1zxCb8ZV8ux3zg'
HDS_LEVELS_NAME = "THE List"
HDS_PLATFORMER_LEVELS_NAME = "THE Plat List"

FRUITY_LEVELS_HDS = {
    "Limen                                         its really big so you can see it better": "Limen",
    "ABLAZE (New Info)": "ABLAZE",
    "Shackles by Cheeseman": "Shackles",
    "Ti dichario fumato": "Ti dichiaro fumato",
    # The sheet strikes through "NightRise" and the API returns it as plain
    # text, so the prefix has to go. The real level is "Night of Demon" (11692294).
    "NightRise Night of Demon": "Night of Demon",
    # Letter case only; see the note in FRUITY_LEVELS_NLW.
    "Luciana": "luciana",
    "Melancoland": "melancoland",
    "Only the Fallen": "Only The Fallen",
    "Out of this World": "Out of This World",
    "Piece of CAKE": "Piece Of CAKE",
    "Portal Trials": "portal trials",
    "Shapes and Beats": "shapes and beats",
    "Stereo Madness V8": "Stereo Madness v8",
    "The Swing of Things": "The Swing Of Things",
    "The valhalla ii": "The valhalla II",
    "Theory of AnnoPower": "Theory Of AnnoPower",
    "TheoryofNightmares2": "TheoryOfNightmares2",
    # "Hdl level mix" is deliberately NOT renamed to its lowercase real name
    # (id 109172971, stars 0): metadata matching only accepts demon results,
    # and renaming changes the cache key, so the level would lose its id and
    # never match again. Cosmetic case fixes are only safe for demons.
}

FRUITY_CREATORS_HDS = {
    # NO IDEA BUT DONT DELETE
    'durainhead': 'durianhead',
    'EnezoGD': 'EnenzoGD',
    'iIHogartIi': 'IHogartI',
}

# ------------------------------
# IDS 常量
# ------------------------------
IDS_ID = '15ehtAIpCR8s04qIb8zij9sTpUdGJbmAE_LDcfVA3tcU'
IDS_LEVELS_NAME = "Tha Levels"
IDS_PLATFORMER_LEVELS_NAME = "Tha Platformer Levels"

FRUITY_LEVELS_IDS = {
    'The                             Place': 'The  Place',
    '\'10': '10',
    '(m)ORBJECT': 'ORBJECT',
    'Dark matter (Real)': 'Dark matter',
    'Versus... MR. BEAST!!!': 'Vers',
    'El Dorado': 'El Dorado ',
    'Photovoltaic ': 'Photovoltaic',
    'Disconnect ': 'Disconnect',
    # "Big BooM!!" and "Sonic BooM!!" dropped their "!!"; the rest differ only
    # by letter case. See the note in FRUITY_LEVELS_NLW.
    'Back on Track': 'Back On Track',
    'Big BooM!!': 'Big Boom',
    'Dark Nebula': 'Dark nebula',
    'Ditched Factory': 'ditched factory',
    'Girls and Boys': 'Girls and boys',
    'Hyper Drivers': 'Hyper drivers',
    'Make It Better': 'Make it Better',
    'Mojito Funk': 'Mojito funk',
    'Nuclear': 'nuclear',
    'Puzzle Trials': 'Puzzle trials',
    'Shape of the Sun': 'Shape Of The Sun',
    'Shoebill Premium': 'shoebill premium',
    'Sonic BooM!!': 'Sonic Boom',
    'TV Time': 'TV time',
}

FRUITY_CREATORS_IDS = {
    'Kapycta9️⃣9️⃣9️⃣': 'Kapycta999',
    'Shocksidan': 'Shocksidian',
    'Blueskiii and more': 'Blueskii & more',
    'Blueskiii & more': 'Blueskii & more',
    'fladdalt': 'fladalt',
    'Kazenishi & More': 'Kazeshini',
    'KingEggplant897': 'KingEggplant987',
    'kosmobold': 'cosmokobold',
    'Kracko0': 'KrackoO',
    'llert': 'llertt',
    'Noreiga': 'Noriega',
    'ryouu': 'ryoou',
    'sccyt': 'sscyt',
    'TOA5T3R': 'T0A5T3R',
    'Umbraveliathan': 'Umbraleviathan',
    'lLRELL': 'ILRELL',
    'sendxx': 'sendoxx',
    # The IDS sheet credits this row's previous level author; the in-game
    # uploader account (and author of "hope") is SaQreeZ.
    'not no ob': 'SaQreeZ',
}

# ------------------------------
# LW 常量
# ------------------------------
LW_ID = '15YvW2rRQKlkNpdFMTaRt9CWefDkng6BSh6xRDXSw9r8'
LW_LEVELS_NAME = "Tha Levles"
LW_PENDING_LEVELS_NAME = "Pending Levles"

# ------------------------------
# PlatDiff 常量
# ------------------------------
PLAT_DIFF_ID = "1ApwiAVAcBmfyoPW3wvDzc8JvY4Lfg5tFsPlYg3DNWhc"
PLAT_DIFF_NAME = "The Chart"
