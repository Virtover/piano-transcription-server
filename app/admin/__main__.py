"""Administration commands. Run them in the API container, which has the
billing database:

    docker compose exec api python -m app.admin status
    docker compose exec api python -m app.admin jobs --failed --since 1d
    docker compose exec api python -m app.admin user user@example.com
    docker compose exec api python -m app.admin billing --per month
    docker compose exec api python -m app.admin limits
    docker compose exec api python -m app.admin e2e --backend remote

On the host, `python scripts/admin.py` runs them in the container for you.

Every change is written to the audit log (`audit`), and the destructive ones
and those that affect a user need a --reason. Changes to jobs and users show
what they will do and ask first; --yes skips the question, and deleting an
account asks you to type its email. --dry-run shows a change without making
it. Every command takes --json.
"""

import argparse
import sys

from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app import announcements, developer_ads, e2e
from app.admin import ads, announce, audit, jobs, limits, nodes, report, status, users, web
from app.admin.common import AdminError, default_actor

# Errors that mean a service is not reachable, not a fault of the command.
UNREACHABLE: tuple[type[Exception], ...] = (RedisConnectionError, RedisTimeoutError)
try:
    import psycopg

    UNREACHABLE += (psycopg.OperationalError,)
except ImportError:  # pragma: no cover - psycopg is installed with the API
    pass


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="python -m app.admin", description="Operate the transcription server.")
    root.add_argument("--debug", action="store_true", help="show the traceback when a service cannot be reached")
    commands = root.add_subparsers(dest="command", required=True)

    # Options of every command that only reads.
    reads = argparse.ArgumentParser(add_help=False)
    reads.add_argument("--json", action="store_true", help="print JSON instead of text")
    # Options of every command that changes something.
    actor = default_actor()
    changes = argparse.ArgumentParser(add_help=False)
    changes.add_argument("--by", default=actor, help=f"who is acting, for the audit log (default: {actor})")
    changes.add_argument("--reason", help="why, for the audit log; never an email address")
    changes.add_argument("--dry-run", action="store_true", help="show what would change, and change nothing")
    changes.add_argument("--json", action="store_true", help="print JSON; needs --yes where the command asks")
    asks = argparse.ArgumentParser(add_help=False)
    asks.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    expires = argparse.ArgumentParser(add_help=False)
    expires.add_argument("--for", dest="for_", metavar="DURATION", help="remove it on its own after this time, for example 2h")

    command = commands.add_parser("status", parents=[reads], help="jobs, workers, queues, disk, and pending maintenance now")
    command.set_defaults(run=status.run)

    job_commands = commands.add_parser("jobs", parents=[reads], help="list jobs; show, cancel, or requeue one")
    job_commands.add_argument("--failed", action="store_true", help="only failed jobs")
    job_commands.add_argument("--status", choices=jobs.STATUSES)
    job_commands.add_argument("--backend", choices=["local", "remote"])
    job_commands.add_argument("--mode", choices=(*jobs.MODES, *jobs.MODE_ALIASES), help="piano or ensemble jobs")
    job_commands.add_argument("--user", help="email address or user ID")
    job_commands.add_argument("--since", help="only jobs created within this time, for example 1d")
    job_commands.add_argument("--limit", type=int, default=30, help="most jobs to list (default: 30)")
    job_commands.set_defaults(run=jobs.run_list)
    job_actions = job_commands.add_subparsers(dest="action")
    command = job_actions.add_parser("show", parents=[reads], help="everything known about one job, including the full error")
    command.add_argument("job", help="job ID, or its first characters")
    command.set_defaults(run=jobs.run_show)
    command = job_actions.add_parser("cancel", parents=[changes, asks], help="cancel a queued or processing job")
    command.add_argument("job", help="job ID, or its first characters")
    command.add_argument("--refund", action="store_true", help="charge nothing, for a job stuck through no fault of the user")
    command.set_defaults(run=jobs.run_cancel)
    command = job_actions.add_parser("requeue", parents=[changes, asks], help="queue a failed link job again")
    command.add_argument("job", help="job ID, or its first characters")
    backend = command.add_mutually_exclusive_group()
    backend.add_argument("--local", dest="backend", action="store_const", const="local", help="run it on this server")
    backend.add_argument("--remote", dest="backend", action="store_const", const="remote", help="run it on RunPod")
    command.set_defaults(run=jobs.run_requeue)

    user_commands = commands.add_parser("user", parents=[reads], help="one user's account; credit or delete it")
    user_commands.add_argument("user", help="email address or user ID")
    user_commands.set_defaults(run=users.run_show)
    user_actions = user_commands.add_subparsers(dest="action")
    command = user_actions.add_parser("credit", parents=[changes, asks], help="add minutes, or take them with a negative number")
    command.add_argument("minutes", type=int)
    command.set_defaults(run=users.run_credit)
    command = user_actions.add_parser(
        "developer", parents=[changes, asks], help="make the account a developer's, whose jobs are never charged, or end that"
    )
    command.add_argument("state", choices=["on", "off"])
    command.set_defaults(run=users.run_developer)
    command = user_actions.add_parser(
        "grant", parents=[changes, asks],
        help="give the account (or an email address without one) a title the apps show on its balance, "
             "and unlimited transcriptions; or end that with off",
    )
    command.add_argument("state", nargs="?", choices=["on", "off"], default="on")
    command.add_argument("--title", help=f"shown on the balance, at most {users.TITLE_LENGTH} characters, such as Unlimited")
    command.add_argument("--shown-reason", help="why it was given, shown to the user with the title")
    command.add_argument("--unlimited", action="store_true",
                         help="jobs never charged, and the longest video any plan allows")
    command.set_defaults(run=users.run_grant)
    command = user_actions.add_parser("delete", parents=[changes, asks], help="delete the account and its data")
    command.set_defaults(run=users.run_delete)

    command = commands.add_parser("users", help="find accounts")
    user_searches = command.add_subparsers(dest="action", required=True)
    command = user_searches.add_parser("find", parents=[reads], help="accounts whose email address or user ID contains the text")
    command.add_argument("text", help=f"at least {users.SEARCH_LENGTH} characters, such as part of an email address")
    command.set_defaults(run=users.run_find)
    command = user_searches.add_parser(
        "credit-all", parents=[changes, asks], help="give every account paid minutes; asks you to type a confirmation"
    )
    command.add_argument("minutes", type=int)
    command.set_defaults(run=users.run_credit_all)
    command = user_searches.add_parser(
        "credit-all-undo", parents=[changes, asks],
        help="take a grant to every account back, as far as each account has the minutes left",
    )
    command.add_argument("grant", help="the grant's ID, from users grants")
    command.set_defaults(run=users.run_credit_all_undo)
    command = user_searches.add_parser("grants", parents=[reads], help="the latest grants to every account")
    command.set_defaults(run=users.run_grants)

    command = commands.add_parser("billing", parents=[reads], help="minutes sold, free, and used; negative balances; job time")
    command.add_argument("--per", choices=sorted(report.PERIOD_FORMATS), default="day", help="group per day or month (default: day)")
    command.add_argument("--since", default="30d", help="how far back (default: 30d)")
    command.add_argument("--remote-price-per-hour", type=float, help="your remote GPU price per hour, to estimate the cost")
    command.set_defaults(run=report.run)
    billing_actions = command.add_subparsers(dest="action")
    command = billing_actions.add_parser(
        "mark-tests", parents=[changes],
        help="ask Google again about stored purchases, and count the test and promo ones apart from sales",
    )
    command.add_argument("--limit", type=int, default=report.MARK_LIMIT, help=f"most purchases and most subscriptions per run (default: {report.MARK_LIMIT})")
    command.add_argument("--restart", action="store_true", help="start again from the first purchase")
    command.set_defaults(run=report.run_mark_tests)

    limit_commands = commands.add_parser("limits", parents=[reads], help="show or change temporary controls")
    limit_commands.set_defaults(run=limits.run_show)
    limit_actions = limit_commands.add_subparsers(dest="action")
    command = limit_actions.add_parser("pause", parents=[changes, expires], help="refuse new submissions; jobs continue")
    command.add_argument("--message", help="what users are told")
    command.set_defaults(run=limits.run_pause)
    command = limit_actions.add_parser("resume", parents=[changes], help="accept new submissions again")
    command.set_defaults(run=limits.run_resume)
    command = limit_actions.add_parser("links", parents=[changes, expires], help="turn video links off or on; uploads stay on")
    command.add_argument("state", choices=["off", "on"])
    command.add_argument("--message", help="what users are told while links are off")
    command.set_defaults(run=limits.run_links)
    command = limit_actions.add_parser("sites", parents=[changes], help="accept links again after a video site refused the server")
    command.add_argument("state", choices=["reset"])
    command.add_argument("site", nargs="?", help="a host such as youtube.com; every site if left out")
    command.set_defaults(run=limits.run_sites)
    command = limit_actions.add_parser("block", parents=[changes, expires], help="stop a user from starting transcriptions")
    command.add_argument("user", help="email address or user ID")
    command.set_defaults(run=limits.run_block)
    command = limit_actions.add_parser("unblock", parents=[changes], help="let a blocked user start transcriptions again")
    command.add_argument("user", help="email address or user ID")
    command.set_defaults(run=limits.run_unblock)
    command = limit_actions.add_parser("per-user", parents=[changes, expires], help="change the per-user job limit, or `default`")
    command.add_argument("limit", help="jobs in progress per user, or `default`")
    command.set_defaults(run=limits.run_per_user)

    announce_commands = commands.add_parser("announce", parents=[reads], help="messages the apps show; add or end one")
    announce_commands.add_argument("--all", action="store_true", help="also those that have ended")
    announce_commands.set_defaults(run=announce.run_list)
    announce_actions = announce_commands.add_subparsers(dest="action")
    command = announce_actions.add_parser("add", parents=[changes, asks, expires], help="publish an announcement; plain text, English required")
    command.add_argument("id", nargs="?", help="a short name, such as play-takedown; apps remember dismissals by it. "
                         "Made from the title if left out, with a number added if it is taken")
    command.add_argument("--title", required=True, help=f"English title, at most {announcements.TITLE_LENGTH} characters")
    command.add_argument("--body", required=True, help=f"English text, at most {announcements.BODY_LENGTH} characters; \n starts a new line")
    command.add_argument("--severity", choices=announcements.SEVERITIES, default="info", help="info, warning, or critical (default: info)")
    command.add_argument("--link", help="an https link the app offers to open")
    command.add_argument("--link-label", help="English text of the link's button")
    command.add_argument("--translation", action="append", nargs="+", metavar="TEXT",
                         help="LANGUAGE TITLE BODY [LINK_LABEL], for example pl \"Tytuł\" \"Treść\"; repeat for more languages")
    command.add_argument("--platform", action="append", help="only apps on this platform, such as android; repeat for more")
    command.add_argument("--billing", action="append", choices=announcements.BILLING_PROVIDERS,
                         help="only builds that bill through this; repeat for more. Apps that do not say are google_play")
    command.add_argument("--updates", action="append", choices=announcements.UPDATE_SOURCES,
                         help="only builds that update from this; repeat for more. Apps that do not say are google_play")
    command.add_argument("--min-version", type=int, help="only apps of this version code and later")
    command.add_argument("--max-version", type=int, help="only apps of this version code and earlier")
    command.add_argument("--start", metavar="DURATION", help="start after this time, for example 2h; now if left out")
    dismissing = command.add_mutually_exclusive_group()
    dismissing.add_argument("--dismissible", dest="dismissible", action="store_const", const=True,
                            help="users may hide it (the default, except for critical)")
    dismissing.add_argument("--not-dismissible", dest="dismissible", action="store_const", const=False,
                            help="users cannot hide it (the default for critical)")
    command.add_argument("--replace", action="store_true", help="overwrite the announcement with this ID")
    command.set_defaults(run=announce.run_add)
    command = announce_actions.add_parser("end", parents=[changes, asks], help="stop showing an announcement; it is kept, ended")
    command.add_argument("id")
    command.set_defaults(run=announce.run_end)

    ad_commands = commands.add_parser("ads", parents=[reads], help="the made-up ads developers' apps show when idle; add or end one")
    ad_commands.add_argument("--all", action="store_true", help="also those that have ended")
    ad_commands.set_defaults(run=ads.run_list)
    ad_actions = ad_commands.add_subparsers(dest="action")
    command = ad_actions.add_parser("add", parents=[changes, asks], help="store an ad with the app's drawings; images only from the admin web page")
    command.add_argument("id", nargs="?", help="a short name; made from the product if left out")
    for name, length in developer_ads.LENGTHS.items():
        command.add_argument(f"--{name}", required=True, help=f"at most {length} characters" + ("; \n starts a new line" if name == "body" else ""))
    command.add_argument("--font", choices=developer_ads.FONTS, default="random", help="default: random")
    command.add_argument("--art", choices=developer_ads.ARTS, default="random", help="the app's drawing for its banner; default: random")
    command.add_argument("--colors", nargs=2, metavar="#RRGGBB", help="the banner's two colours; random if left out")
    command.add_argument("--replace", action="store_true", help="overwrite the ad with this ID, and show it again if it ended")
    command.set_defaults(run=ads.run_add)
    command = ad_actions.add_parser("show", parents=[changes], help="make developers' open apps show an ad now")
    command.add_argument("id", nargs="?", help="a stored ad")
    command.add_argument("--app", choices=("random", *developer_ads.APP_ADS), help="one of the app's own ads instead")
    command.set_defaults(run=ads.run_show)
    command = ad_actions.add_parser("end", parents=[changes, asks], help="stop showing an ad; it is kept, ended")
    command.add_argument("id")
    command.set_defaults(run=ads.run_end)

    node_commands = commands.add_parser("nodes", parents=[reads], help="a home cluster's devices; switch them and their tasks")
    node_commands.set_defaults(run=nodes.run_list)
    node_actions = node_commands.add_subparsers(dest="action")
    for state, text in (("on", "let a device take work again"), ("off", "stop a device taking work; its running jobs finish")):
        command = node_actions.add_parser(state, parents=[changes], help=text)
        command.add_argument("node", help="the device's name, or hub")
        command.set_defaults(run=nodes.run_switch, state=state)
    for action, text in (("allow", "let a device run these tasks"), ("deny", "stop a device running these tasks")):
        command = node_actions.add_parser(action, parents=[changes], help=text)
        command.add_argument("node", help="the device's name, or hub")
        command.add_argument("tasks", nargs="+", help=f"{', '.join(nodes.cluster.TASKS)}, or all")
        command.set_defaults(run=nodes.run_allow)
    # Run by scripts/admin.py nodes invite and revoke, which also write the files.
    command = node_actions.add_parser("register", parents=[changes], help=argparse.SUPPRESS)
    command.add_argument("node")
    command.add_argument("tasks", nargs="+")
    command.set_defaults(run=nodes.run_register)
    command = node_actions.add_parser("forget", parents=[changes], help=argparse.SUPPRESS)
    command.add_argument("node")
    command.set_defaults(run=nodes.run_forget)

    command = commands.add_parser(
        "e2e", parents=[reads], help="run real test jobs end to end and check their MIDI; unbilled (docs/testing.md)"
    )
    command.add_argument("--case", choices=sorted(e2e.CASES), help="one case only (default: all)")
    command.add_argument("--mode", choices=e2e.MODES, help="one mode only (default: both, ensemble when it is on)")
    command.add_argument("--backend", choices=("auto", "local", "remote"), default="auto",
                         help="where the jobs run: as the server places them (default), its own workers, or RunPod")
    command.add_argument("--timeout", type=float, default=900, help="seconds to wait for all jobs (default: 900)")
    command.add_argument("--keep", action="store_true", help="keep the jobs and their files afterwards")
    command.set_defaults(run=e2e.run)

    command = commands.add_parser("audit", parents=[reads], help="recent admin actions")
    command.add_argument("--limit", type=int, default=30, help="most actions to list (default: 30)")
    command.set_defaults(run=audit.run)

    web_commands = commands.add_parser("web", parents=[reads], help="the admin web page's access; raise it again")
    web_commands.set_defaults(run=web.run_show)
    web_actions = web_commands.add_subparsers(dest="action")
    command = web_actions.add_parser("restore", parents=[changes, asks], help="remove the lowerings made from the page")
    command.set_defaults(run=web.run_restore)
    return root


def main(arguments: list[str]) -> int:
    args = parser().parse_args(arguments)
    try:
        args.run(args)
    except AdminError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except UNREACHABLE as error:
        if args.debug:
            raise
        print(
            f"error: Redis or the billing database cannot be reached ({type(error).__name__}: {error}). "
            "Is the stack running? --debug shows the traceback.",
            file=sys.stderr,
        )
        return 2
    except (EOFError, KeyboardInterrupt):
        print("\nStopped. Nothing more was changed", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
