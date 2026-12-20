#!/usr/bin/env python3
"""Zero-LLM deterministic test scaffolder for Cockatrice rules & movecard slices.

Creates focused rules (`tests/rules/<name>.cpp`) and/or movecard (`tests/movecard_tests/<name>.cpp`)
test skeletons and inserts their target names alphabetically (never at EOF in rules/CMakeLists.txt).
All generated files use LF (`\n`) line endings so pre-pr.sh CR checks pass cleanly.
"""

from __future__ import annotations

import argparse
import os
import re
import sys

RULES_TEMPLATE = """// {title}: {desc}
// Scripts are made-up cards.

#include <gtest/gtest.h>
#include <libcockatrice/rules/card_script.h>
#include <libcockatrice/rules/script_support.h>

using namespace rules;

namespace
{{
bool supported(const char *ability, const char *extra = "")
{{
    const QString text = QStringLiteral("Name:Test\\nManaCost:1\\nTypes:Sorcery\\nA:SP$ ") +
                         QString::fromLatin1(ability) + QLatin1Char('\\n') + QString::fromLatin1(extra);
    const FaceSupport s = checkSupport(CardScript::parse(text).faces[0]);
    return s.abilities.size() == 1 && s.abilities[0].supported;
}}
}} // namespace

TEST({suite}, TodoReplaceWithFailingCheck)
{{
    // TODO(slice): replace with real supported / unsupported checks for this slice.
    EXPECT_TRUE(supported("Draw | NumCards$ 1"));
}}
"""

MOVECARD_TEMPLATE = """/** @file {filename}
 *  @brief {title}: {desc}
 *         Uses made-up scripts only.
 *  @ingroup Tests
 */

#include "game/game_config.h"
#include "game/server_card.h"
#include "game/server_cardzone.h"
#include "game/server_game.h"
#include "game/server_player.h"
#include "server_abstractuserinterface.h"
#include "server_response_containers.h"
#include "server_room.h"
#include "server_test_helpers.h"

#include <QList>
#include <QString>
#include <gtest/gtest.h>
#include <libcockatrice/deck_list/deck_list.h>
#include <libcockatrice/protocol/pb/command_move_card.pb.h>
#include <libcockatrice/protocol/pb/command_resolve_card.pb.h>
#include <libcockatrice/protocol/pb/command_undo_resolve.pb.h>
#include <libcockatrice/protocol/pb/command_deck_select.pb.h>
#include <libcockatrice/protocol/pb/event_game_log_notice.pb.h>
#include <libcockatrice/protocol/pb/game_commands.pb.h>
#include <libcockatrice/protocol/pb/game_event_container.pb.h>
#include <libcockatrice/protocol/pb/response.pb.h>
#include <libcockatrice/protocol/pb/serverinfo_user.pb.h>
#include <libcockatrice/rng/rng_abstract.h>
#include <libcockatrice/rules/card_script_library.h>
#include <libcockatrice/utility/game_role_info.h>
#include <libcockatrice/utility/zone_names.h>

RNG_Abstract *rng = nullptr; // referenced by the server_remote library

namespace
{{

class QuietRng : public RNG_Abstract
{{
public:
    unsigned int rand(int min, int) override
    {{
        return static_cast<unsigned int>(min);
    }}
}};

class QuietUserInterface : public Server_AbstractUserInterface
{{
public:
    QuietUserInterface(Server *_server, const ServerInfo_User &_userInfo) : Server_AbstractUserInterface(_server)
    {{
        setUserInfo(_userInfo);
    }}
    int getLastCommandTime() const override
    {{
        return 0;
    }}
    bool addSaidMessageSize(int) override
    {{
        return true;
    }}
    void sendProtocolItem(const Response &) override
    {{
    }}
    void sendProtocolItem(const SessionEvent &) override
    {{
    }}
    void sendProtocolItem(const GameEventContainer &) override
    {{
    }}
    void sendProtocolItem(const RoomEvent &) override
    {{
    }}
}};

class ScriptedServer : public FakeServer
{{
public:
    rules::CardScriptLibrary library;
    const rules::CardScriptLibrary *getCardScriptLibrary() const override
    {{
        return &library;
    }}
}};

const char *kScripts[][2] = {{
    {{"bear", "Name:Test Bear\\nManaCost:1 G\\nTypes:Creature Bear\\nPT:2/2\\n"}},
    // TODO(slice): add made-up card scripts here and in makeDeck().
}};

std::string makeDeck()
{{
    DeckList deck;
    for (int i = 0; i < 30; ++i) {{
        deck.addCard("Test Bear", "main");
    }}
    return deck.writeToString_Native().toStdString();
}}

class {suite} : public ::testing::Test
{{
protected:
    QuietRng testRng;
    ScriptedServer server;
    Server_Room room{{0, 0, "", "", "", "", false, "", {{}}, &server}};
    ServerInfo_User users[3];
    QuietUserInterface *uis[3] = {{}};
    Server_Game *game = nullptr;
    Server_Player *players[3] = {{}};

    void SetUp() override
    {{
        rng = &testRng;
        for (const auto &[path, text] : kScripts) {{
            server.library.addScript(path, text);
        }}
        for (int i = 0; i < 3; ++i) {{
            users[i].set_name(std::string(1, char('A' + i)));
            users[i].set_user_level(ServerInfo_User::IsRegistered);
            uis[i] = new QuietUserInterface(&server, users[i]);
        }}
    }}

    void TearDown() override
    {{
        delete game;
        for (auto *ui : uis) {{
            delete ui;
        }}
        rng = nullptr;
    }}

    void startGame(bool commander = false, bool automate = true)
    {{
        GameConfig config{{.creatorInfo = users[0],
                          .gameId = 1,
                          .description = QString(),
                          .password = QString(),
                          .maxPlayers = 3,
                          .gameTypes = QList<int>(),
                          .onlyBuddies = false,
                          .onlyRegistered = false,
                          .spectatorsAllowed = false,
                          .spectatorsNeedPassword = false,
                          .spectatorsCanTalk = false,
                          .spectatorsSeeEverything = false,
                          .startingLifeTotal = 40,
                          .shareDecklistsOnLoad = false,
                          .shufflePlayers = false,
                          .commanderRules = commander,
                          .automateCardEffects = automate}};
        game = new Server_Game(config, &room);
        ResponseContainer rc(0);
        for (auto *ui : uis) {{
            game->addPlayer(ui, rc, GameRoleInfo{{}}, false);
        }}
        const auto all = game->getPlayers();
        for (int i = 0; i < 3; ++i) {{
            players[i] = qobject_cast<Server_Player *>(all.value(i));
            ASSERT_NE(players[i], nullptr);
            Command_DeckSelect cmd;
            cmd.set_deck(makeDeck());
            GameEventStorage ges;
            ASSERT_EQ(players[i]->cmdDeckSelect(cmd, rc, ges), Response::RespOk);
            players[i]->setReadyStart(true);
        }}
        QMetaObject::invokeMethod(game, "doStartGameIfReady", Qt::DirectConnection, Q_ARG(bool, false));
        ASSERT_TRUE(game->getGameStarted());
    }}

    static Server_CardZone *zone(Server_Player *player, const char *name)
    {{
        return player->getZones().value(name, nullptr);
    }}

    static Server_Card *put(Server_Player *player, const QString &name, const char *to = ZoneNames::TABLE)
    {{
        for (const char *from : {{ZoneNames::HAND, ZoneNames::DECK}}) {{
            const QList<Server_Card *> cards = zone(player, from)->getCards();
            for (int i = 0; i < cards.size(); ++i) {{
                if (cards[i]->getName() == name) {{
                    const QList<Server_Card *> before = zone(player, to)->getCards();
                    CardToMove move;
                    move.set_card_id(qstrcmp(from, ZoneNames::DECK) == 0 ? i : cards[i]->getId());
                    GameEventStorage ges;
                    EXPECT_EQ(player->moveCard(ges, zone(player, from), {{&move}}, zone(player, to), 0, 0),
                              Response::RespOk);
                    for (Server_Card *moved : zone(player, to)->getCards()) {{
                        if (!before.contains(moved)) {{
                            return moved;
                        }}
                    }}
                }}
            }}
        }}
        ADD_FAILURE() << "no " << name.toStdString();
        return nullptr;
    }}

    static Response::ResponseCode resolve(Server_Player *player, Server_Card *card, GameEventStorage &ges)
    {{
        Command_ResolveCard cmd;
        cmd.set_card_id(card ? card->getId() : 12345);
        ResponseContainer rc(0);
        return player->cmdResolveCard(cmd, rc, ges);
    }}

    static Response::ResponseCode undoResolve(Server_Player *player, GameEventStorage &ges)
    {{
        Command_UndoResolve cmd;
        ResponseContainer rc(0);
        return player->cmdUndoResolve(cmd, rc, ges);
    }}

    static QString noticeText(const GameEventStorage &ges)
    {{
        for (const auto &gec : ges.getGameEventList()) {{
            if (gec.has_event() && gec.event().HasExtension(Event_GameLogNotice::ext)) {{
                return QString::fromStdString(gec.event().GetExtension(Event_GameLogNotice::ext).message());
            }}
        }}
        return {{}};
    }}
}};

TEST_F({suite}, TodoReplaceWithFailingServerTest)
{{
    // TODO(slice): test normal resolution, undoResolve(), and automation-off / manual refusal.
    startGame();
    EXPECT_NE(put(players[0], "Test Bear"), nullptr);
}}

}} // namespace
"""


def to_pascal(name: str) -> str:
    parts = [p for p in re.split(r"[^a-zA-Z0-9]+", name) if p]
    return "".join(p[:1].upper() + p[1:] for p in parts)


def write_lf(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text.replace("\r\n", "\n"))


def register_rules_test(wt: str, target_name: str, src_name: str) -> str:
    cmake_path = os.path.join(wt, "tests", "rules", "CMakeLists.txt")
    with open(cmake_path, "r", encoding="utf-8", errors="replace") as f:
        raw = f.read()
    if re.search(rf"\b{re.escape(target_name)}\b", raw):
        return f"already listed in tests/rules/CMakeLists.txt"

    eol = "\r\n" if "\r\n" in raw else "\n"
    new_line = f"cockatrice_add_test(NAME {target_name} SOURCES {src_name} LIBS libcockatrice_rules)"
    lines = raw.splitlines()
    start_idx = next((i for i, l in enumerate(lines) if "Standalone rules tests" in l), 0)

    insert_idx = None
    fallback_idx = None
    pat = re.compile(r"cockatrice_add_test\(\s*NAME\s+([A-Za-z0-9_]+)")
    for i in range(start_idx, len(lines)):
        m = pat.search(lines[i])
        if m:
            fallback_idx = i
            if m.group(1) > target_name:
                insert_idx = i
                break

    if insert_idx is None:
        insert_idx = fallback_idx if fallback_idx is not None else len(lines)
    lines.insert(insert_idx, new_line)

    out = eol.join(lines) + (eol if raw.endswith(("\n", "\r\n")) else "")
    with open(cmake_path, "wb") as f:
        f.write(out.encode("utf-8"))
    return f"inserted before index {insert_idx} in tests/rules/CMakeLists.txt"


def register_movecard_test(wt: str, target_name: str) -> str:
    list_path = os.path.join(wt, "tests", "movecard_tests", "test-list.cmake")
    with open(list_path, "r", encoding="utf-8", errors="replace") as f:
        raw = f.read()
    if re.search(rf"^\s*{re.escape(target_name)}\s*$", raw, re.M):
        return f"already listed in tests/movecard_tests/test-list.cmake"

    eol = "\r\n" if "\r\n" in raw else "\n"
    lines = raw.splitlines()
    start_idx = next((i for i, l in enumerate(lines) if "set(MOVECARD_STANDARD_TESTS" in l), 0)
    end_idx = next((i for i in range(start_idx + 1, len(lines)) if lines[i].strip() == ")"), len(lines))

    insert_idx = end_idx
    for i in range(start_idx + 1, end_idx):
        s = lines[i].strip()
        if s and not s.startswith("#") and s > target_name:
            insert_idx = i
            break
    lines.insert(insert_idx, f"  {target_name}")
    out = eol.join(lines) + (eol if raw.endswith(("\n", "\r\n")) else "")
    with open(list_path, "wb") as f:
        f.write(out.encode("utf-8"))
    return f"inserted at line {insert_idx + 1} in tests/movecard_tests/test-list.cmake"


def normalize_test_name(raw: str) -> str:
    stem = os.path.splitext(os.path.basename(raw.strip()))[0]
    if not stem.endswith("_test"):
        stem += "_test"
    return stem


def main() -> int:
    parser = argparse.ArgumentParser(description="Scaffold tests and alphabetical CMake entries.")
    parser.add_argument("--worktree", required=True)
    parser.add_argument("--slug", required=True)
    parser.add_argument("--rules-test", default="", help="Rules test target/file stem (e.g. valid_selector_shares_test)")
    parser.add_argument("--movecard-test", default="", help="Movecard test target/file stem")
    parser.add_argument("--title", default="")
    parser.add_argument("--desc", default="Focused slice tests")
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()

    wt = args.worktree.strip()
    if not os.path.isfile(os.path.join(wt, "CMakeLists.txt")):
        print(f"ERROR: invalid worktree: {wt}", file=sys.stderr)
        return 2
    if not args.rules_test and not args.movecard_test:
        print("ERROR: pass at least one of --rules-test or --movecard-test", file=sys.stderr)
        return 2

    title = args.title or args.slug.upper()

    if args.rules_test:
        tname = normalize_test_name(args.rules_test)
        fname = f"{tname}.cpp"
        fpath = os.path.join(wt, "tests", "rules", fname)
        if os.path.exists(fpath) and not args.overwrite:
            print(f"SKIP rules file exists: {fpath}")
        else:
            body = RULES_TEMPLATE.format(title=title, desc=args.desc, suite=to_pascal(tname))
            write_lf(fpath, body)
            print(f"CREATED {fpath}")
        msg = register_rules_test(wt, tname, fname)
        print(f"REGISTERED {tname}: {msg}")

    if args.movecard_test:
        tname = normalize_test_name(args.movecard_test)
        fname = f"{tname}.cpp"
        fpath = os.path.join(wt, "tests", "movecard_tests", fname)
        if os.path.exists(fpath) and not args.overwrite:
            print(f"SKIP movecard file exists: {fpath}")
        else:
            body = MOVECARD_TEMPLATE.format(filename=fname, title=title, desc=args.desc, suite=to_pascal(tname))
            write_lf(fpath, body)
            print(f"CREATED {fpath}")
        msg = register_movecard_test(wt, tname)
        print(f"REGISTERED {tname}: {msg}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
