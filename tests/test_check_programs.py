from __future__ import annotations

import pytest

from alysis_code.agent.verification_evidence import command_is_qualifying_execution_evidence
from alysis_code.check_programs import no_test_ran
from alysis_code.verification_command_analysis import analyze_verification_command
from alysis_code.verify_gate import assess_verification_command_execution


@pytest.mark.parametrize(
    ("command", "family"),
    [
        ("bun test", "bun:test"),
        ("deno test -A", "deno:test"),
        ("npx vitest run src/κείμενο.test.ts", "vitest"),
        ("npx --yes jest", "jest"),
        ("npm exec -- jest --ci", "jest"),
        ("pnpm vitest run", "vitest"),
        ("node node_modules/.bin/vitest run", "vitest"),
        ("npx playwright test", "playwright:test"),
        ("vendor/bin/phpunit", "phpunit"),
        ("php vendor/bin/phpunit --filter Größe", "phpunit"),
        ("php artisan test", "artisan:test"),
        ("composer test", "composer:test"),
        ("bundle exec rspec", "rspec"),
        ("bundle exec rake test", "rake:test"),
        ("bin/rails test", "rails:test"),
        ("swift test", "swift:test"),
        ("xcodebuild -scheme App test", "xcodebuild:test"),
        ("flutter test", "flutter:test"),
        ("ctest --test-dir build --output-on-failure", "ctest"),
        ("zig build test", "zig:test"),
        ("python manage.py test", "manage.py:test"),
        ("python3 -m tox", "tox"),
        ("mvn -B clean verify", "maven:verify"),
        ("./gradlew :app:test", "gradle:test"),
        ("gradlew.bat clean test", "gradle:test"),
        ("cargo nextest run", "cargo:test"),
        ("cd app && CI=1 npx jest", "jest"),
    ],
)
def test_the_usual_test_programs_of_other_languages_are_tests(command: str, family: str) -> None:
    analysis = analyze_verification_command(command)

    assert analysis.command_family == family
    assert analysis.is_valid_verifier
    assert command_is_qualifying_execution_evidence(command)


@pytest.mark.parametrize(
    "command",
    [
        "npx tsc --noEmit",
        "npx eslint .",
        "pyright",
        "python -m mypy src",
        "go vet ./...",
        "cargo +nightly clippy -- -D warnings",
        "terraform validate",
    ],
)
def test_a_program_that_only_reads_the_code_is_a_check_that_runs_nothing(command: str) -> None:
    assert analyze_verification_command(command).is_valid_verifier
    assert not command_is_qualifying_execution_evidence(command)


@pytest.mark.parametrize(
    "command",
    [
        "npx vitest --watch",
        "vitest list",
        "jest --listTests",
        "tsc --init",
        "eslint . --fix",
        "npx playwright test --list",
        "mvn verify -Dmaven.test.skip=true",
        "mvn -q test -DskipTests",
        "gradle build -x test",
        "composer install",
        "php artisan migrate",
        "rake db:migrate",
        "swift build",
        "npx create-vite app",
        "npm install jest",
        "pnpm add vitest",
        "python app.py",
        "npx",
    ],
)
def test_the_same_programs_doing_something_else_are_no_check(command: str) -> None:
    assert not analyze_verification_command(command).is_valid_verifier


@pytest.mark.parametrize(
    ("command", "output"),
    [
        ("npx jest --passWithNoTests", "No tests found, exiting with code 0"),
        ("npx vitest run", "\nNo test files found, exiting with code 0\n"),
        ("vendor/bin/phpunit", "PHPUnit 11.5\n\nNo tests executed!\n"),
        ("bundle exec rspec", "No examples found.\n\n0 examples, 0 failures\n"),
        ("rake test", "0 runs, 0 assertions, 0 failures, 0 errors, 0 skips"),
        ("swift test", "Executed 0 tests, with 0 failures (0 unexpected) in 0.000 seconds"),
        ("ctest", "Test project /b\nNo tests were found!!!"),
        ("prove -r t", "Files=0, Tests=0,  0 wallclock secs\nResult: NOTESTS"),
        ("mvn -q test", "Tests run: 0, Failures: 0, Errors: 0, Skipped: 0"),
    ],
)
def test_a_run_without_a_single_test_proves_nothing(command: str, output: str) -> None:
    assessment = assess_verification_command_execution(command=command, exit_code=0, output=output)
    assert assessment.real_execution is False


@pytest.mark.parametrize(
    ("command", "output"),
    [
        ("npx jest", "Tests:       3 passed, 3 total"),
        ("vendor/bin/phpunit", "OK (12 tests, 30 assertions)"),
        ("bundle exec rspec", "Größe prüfen\n\n4 examples, 0 failures"),
        # Swift counts its older and its newer tests apart; Rake prints one summary per folder.
        ("swift test", "Executed 0 tests, with 0 failures\n✔ Test run with 5 tests passed"),
        ("rake test", "0 runs, 0 assertions, 0 failures\n7 runs, 9 assertions, 0 failures"),
        ("npx vitest run", ""),
    ],
)
def test_a_run_with_tests_counts(command: str, output: str) -> None:
    assessment = assess_verification_command_execution(command=command, exit_code=0, output=output)
    assert assessment.real_execution is True


def test_a_program_that_prints_no_tests_by_the_way_is_not_taken_at_its_word() -> None:
    assert not no_test_ran("2 passed\nno tests found in extra/")
    assert not no_test_ran("saved 0 tests drafts later")
