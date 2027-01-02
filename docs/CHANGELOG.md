# Changelog

## 0.18.18 - 2027-01-02

### Owls

- Owls in Alysis Cloud get the changes in this part only with a new Cloud image.
- Owls start their helpers on your computer more reliably.
- An owl waits for a command on your computer for as long as you take to answer the question, or as long as the command runs, and then shows its result. When it stops waiting, it says so in its own words. Before, the chat said that the owl couldn't verify the result.
- After you allow an owl to change something in a connected app, such as a new calendar entry, or to use a tool server you added yourself, you get its answer. Before, the chat said that the owl couldn't verify the result, although the app had answered. When the app reports an error, or the owl breaks off before it answers, the chat still says that it couldn't confirm whether anything changed.
- When the model writes nothing more after an owl's finished answer, the answer is shown after two more tries. Before, it was held back at least six seconds longer, for two more model calls. Work and Code do the same.
- An owl's routine can read the files in that owl's own chats without asking, on Windows, macOS and Linux, and knows which chat it was made in. Before, a daily task about a file you had given the owl found an empty folder, or stopped to ask on every run. Changing a file still asks, and so do your own rules about when to ask, opening a file that may hold a password, and runs started by a mail or another outside event. On Linux everything else in those folders stays closed. ACP: `owlRoutineFolders`.
- When an owl asks before it makes a new file, its card says "Create this file?". Before, it asked about a file change.
- An owl takes a password you write to it, in any language, and uses it for what you asked. Before, some messages with a password were refused. A key, such as one that begins with `sk-`, is still not taken in the chat.
- An owl's steps on its Cloud computer follow the approval level you chose for it, as they do on your phone. At Ask, looking runs by itself and a change asks once or always; at Full access nothing asks. Before, every step there asked, also a look.
- After a step on its Cloud computer or on your phone, you get the owl's answer. Before, the chat said that the owl couldn't verify the result, although the owl had seen it on the screen.
- An owl gets a connected app that was slow to load before your next message. Before, it said in that whole chat that it had no access. Several apps named in one question are found too.
- An owl with a computer of its own uses it when you say "on your computer". Before, a new owl took your computer for it.
- An owl no longer asks you to allow a step that can't run because it left something out.
- An owl waits for a command in its own computer for up to five minutes and tells you what came of it. Before, it lost the result after one minute.
- When you drag something on an owl's computer, the drag starts where you pressed and ends where you let go, also when the computer is slow to answer. Before, it could take hold of what was beside it.
- A long text you type or paste into an owl's computer arrives whole. Before, the end of a very long one was left out without a word.
- An owl can install Python packages on its own computer in the desktop app, from the package index it is allowed to use. Before, every install there stopped at once. The computer gets this with its next image, in the app's update.
- An owl can send a message with a link that lets its reader in, such as a file shared with a signature or a sign-in link. The card warns you that whoever has the link can open what it opens, and you decide. Before, such a message was refused and the owl had to tell you that it couldn't send it. Alysis still holds back the keys and passwords it finds in such a message, also inside a link.
- When background work of an owl stops before it is finished, the owl knows what was written so far and why it stopped, and can finish the rest. Before, it didn't know what had been done.

### PDFs, Office files and pictures

- More kinds of GitHub and Amazon keys are recognised and hidden. Commit hashes and order numbers stay readable.
- Keys and passwords are kept out of more of what Alysis saves on your computer.
- Where no spreadsheet program is installed, a formula that uses a named cell or range with a short name such as Qty, VAT or FX is no longer saved with 0 or its old result. It is left for Excel to calculate, and Alysis says so.
- An Excel file with a formula that shows a time, a date with a time or a length of time is no longer damaged where no spreadsheet program is installed. Working hours, lengths of time and their sums now get their results there, and a file that was damaged this way can be changed again.
- When a command damages an Office file of yours and the file is then moved or deleted, its original stays beside the place it was in, and Alysis still says what was lost. Before, the original was removed at the end of the answer.
- A photo you have changed is sent to the picture service without the notes in it: where and when it was taken, with what camera, and the short clip a phone keeps behind it. Before, that was left out only when the photo had to be turned or made smaller. Your own file stays as it is.

### Long chats and stopping

- Stopping a reply while it asks for your approval is not remembered as a no in the terminal, also when a helper asked. The same goes for a question that one of your hooks asked, in the app too.
- What you add in words while a reply is running stays known to Alysis when you stop the reply and send your message again without one of its files.
- A model that repeats a step and only gets the result it already had is told so, with that result, so that it can do something else or wait longer before it looks again. The step still runs each time, so watching a build or an upload works as before. Only after 200 rounds in a row without anything new, or up to 1,000 when each takes 5 seconds or more, does the reply end and say so. Before, a loop could go on without an end, and every round counted toward your usage.
- On Windows, Alysis is told how to read a text file with Greek, Chinese or accented letters in a command. Windows PowerShell shows the letters of many such files garbled and reports no error.

### Files, commands and model connections

- A program that runs Alysis in a machine with a closed network, such as one that only lets package downloads in, can say so (`ALYSIS_SHELL_SANDBOX_NETWORK_ENDS_HERE`). On Linux, commands there can then install packages and run tests without a person's approval, as commands without a network can. See [Shell sandbox](shell_sandbox.md).
- A code review works with Claude models, and with others that take no format for their answer. Before, the model wasn't told how to write its findings, so the review ended with an error.
- The first command in a new chat of a big project no longer waits until every file has been read for Undo, which took a quarter of an hour for 11,000 files on a slow Windows PC. What Git already holds of unchanged files is copied over in one go, what an earlier chat of the project saved is used again, and the others are read several at a time, each only once.
- On macOS and Linux, a restore point of a project with several thousand files is made also when Git takes its time to read the list of them. Before, it could wait in vain and give up, so changes couldn't be undone.
- A host can choose the reasoning effort per chat (`session.create`'s `reasoning_effort`), so an engine that is already running serves a chat with any effort. In the app, the first message of such a chat no longer waits for a new engine to start.
- An engine that a host starts ahead of time can load what the first chat needs while it waits (`session.prepare`). The first chat then opens much sooner, and on Windows its first command too, most of all on a slow computer.
- After Alysis or the computer was restarted, a chat knows that the previews and background commands it had started are gone. Before, it could give you a dead address and say that it works.
- When the agent looks for a tool that doesn't exist, it is told which ones have similar names, so it goes on sooner.
- On Windows, a check that needs a server running on your computer says that Alysis' sandbox can be why it wasn't reached, and can be run again with access. Before, it looked as if the server didn't answer. This holds only when the server is really there.
- A check or script you asked for counts as run also when it writes a log or makes the file you asked for. Before, the answer ended with a line that something was unconfirmed, or on the command line came twice.
- When Alysis removes a file it didn't write, or changes by hand a file that a check or script made, it is told to say so in its answer.
- The list of files behind @ shows every folder again when the project's `.gitignore` has Windows line ends and an empty line, and a folder of which only some files are ignored (`docs/*` with `!docs/plan.md`). Before, such folders were missing without a word. A file whose name starts with `:!` no longer keeps the list empty.
- On a busy computer, the list of files behind @ in the terminal no longer stays empty because the first look ran out of time: it looks once more, for longer, before it shows nothing.
- The list of files behind @ in the terminal is made much faster in projects with many folders, so it shows all files where it stopped after four seconds before. A folder that can't be read or was just removed no longer empties the whole list.
- On Windows, a command in a Work task without a project gets the real path of its folder from `$PWD`, `Get-Location` and `Resolve-Path`. It was a path on a stand-in drive, which .NET and other programs refused.
- On the command line, a folder with many files is accepted when it is named with `--path`. It was refused like a folder where the command only happened to start.
- Ctrl+C at a question of the plain setup or settings menu goes back or ends it, instead of showing an internal error.
- On the command line, a finished task no longer continues and answers twice because its answer says that it was checked: reading the finished file back counts as looking at it. An answer that names a check nobody made is still sent back, now in every language.
- In the terminal, typing @ also lists a folder of your project called build, dist or coverage when Git tracks files in it, and a small build or dist folder of your own, as the app does.
- In the terminal, typing @ in a large project on a busy computer finds the file: the search goes on where it stopped, and the list says when it is still looking or couldn't list every file.
- When new words are written over a text with more than one look in Word, PowerPoint or Excel, the result of the edit now names the words that lost their bold, italics, colour, size, font or link, so a translated sentence no longer loses its bold part without a word. An Excel cell with several looks keeps those of the words that stay; before, the whole cell went plain.
- Rows that Alysis adds directly below a list in Excel now belong to it: its filter, colour rules, drop-down lists, names, charts and print area grow along, as they mostly do when a person types the row. Where it isn't clear that a range covers the whole list, it stays and Alysis is told to say so. Before, such a row stayed outside without a word.
- A code review looks beyond the changed lines: it reads the changed files and searches for the code, tests and documents that depend on the change. It then checks each problem against the code and leaves out those that turn out wrong. When a mistake is real but the review first said something wrong about it, it corrects that. When the code can't settle one, the review says what is still open. A review takes longer and uses more tokens than before. It leaves out files that Git ignores and files such as `.env` that may hold secrets.
- A code review of a big change looks at all its files, up to 300. Before, it stopped at 120 files, and one long generated file could push out the files after it.
- A long change is reviewed in parts, so less of it is overlooked. A review also works with models and plans that take shorter requests. Before, it ended with an error there.
- A code review in VS Code stops at once when you cancel it.
- A code review reads prices, limits, types and names about tokens as they stand in the code. Before, they were hidden like keys, and the review could report the marker in their place as a mistake.
- A code review reads the code about sign-in, passwords and keys as it stands. Keys and passwords it recognises are still hidden. Before, it could hide a call, a type or a name there, and overlook a mistake in just that line.
- A code review by a model that thinks for long no longer ends with an error because an answer was cut off. The answer is asked for again with less thinking, and then with more room.
- A code review follows the model's answer while it is written, so a model that thinks for more than a minute isn't taken for lost. Before, its first try was cut off, and it had to start over.
- A code review keeps what it has read when a model wants to go on reading for very long. Before, it could drop all of that and look at the changed lines alone, without checking its findings.
- A code review lists the serious problems first. It rates each one again after checking it in the code, and small ones, such as unused code or an outdated comment, are marked low. Before, they could stand between the serious ones with a higher rating.
- A code review knows what a change is for, from the messages of its commits, and reports where the code doesn't do that. It also follows your project's own rules in `REVIEW.md`, `AGENTS.md`, `CLAUDE.md` or `CONVENTIONS.md`, as they stood before the change.
- A code review also names a serious fault that was already there, when the change moves or rewrites that code. It says that the fault is older, and never asks for changes because of it.
- You can tell a code review what to look at and how thorough to be, in your own words. With several models in the `review_models` setting, the first one looks at the change and picks the one that fits: what you ask for decides, then your project's rules, then how hard the change is to judge. The result names the model that reviewed and says why.
- In the terminal on Windows with WSL, links open more safely, also addresses with `&`.
- On a Mac, files that your project's .gitignore leaves out stay out of file lists, searches and the terminal's @ list also when older programs or archives stored their names with the accents apart. Typing @Crème or @Αθήνα in the terminal finds such a folder.
- In a folder without Git, such as a project unpacked from a ZIP file, Alysis' list of files leaves out what the project's .gitignore names, as its search and the terminal's @ list do, and says how many files that were.
- On Windows, when Alysis tries to read a folder as if it were a file, it learns that it is one and how to list it. Before, it was told "Access is denied".
- When Alysis searches with a pattern for a folder and all below it, such as `src/**`, folders that .gitignore leaves out and hidden ones stay out. Before, installed packages and build results inside it could fill the list. A search in a subfolder also follows the .gitignore at the project's top.
- A request that names a file in another folder with "..", such as `../other folder/notes.txt`, no longer shows a failed step before the work, and the file is noted as the place it leads to.
- When you only ask to run checks and one fails, the reply no longer says that its own result is unverified. It says that a check failed.
- A project's own checks, such as `npm run check:prices`, are run as checks right away, also under a name in another language.
- On Windows, a failed command shows the exit code its program gave, not always 1.
- Files that may hold passwords or keys, such as `.env`, are handled with more care in searches, the project map and Git: Alysis names them and asks before it shows what is in them.
- When Alysis may read a file outside the task's folder already, one question covers a change to it and shows the exact lines. Before, there were two: one for the folder and one for the change. A very long change still takes two. An owl's routine that changes a file from the owl's chat asks once too, and the question says that the file is from the chat instead of showing a long path.
- On Windows, Alysis' look at a project's Git changes goes by the same line-end setting as the person's own Git, also when only the Git for Windows installer set it, and files stored with Windows line ends no longer all count as changed. Before, Alysis could name files as changed that nobody had touched.
- On Windows, the everyday questions to Git that the agent types as a command (`git diff --stat`, `--name-status HEAD`, two commits, a file or a folder) are answered as Git answers them. Before, they ended with an error and cost another step. Options that Alysis' own reader does not know go to Git itself, in the sandbox.
- On Windows, Alysis can look at what is in a stash (`git stash show -p`) and use `git fetch -p`. Both were refused as if they would ask something.
- The question before a command names the file with passwords or keys that the command uses.
- On Windows, sending changes to a remote Git repository from Alysis' sandbox asks you first, also in the background.
- Safety checks for commands are more thorough.
- On Windows, a check that Alysis makes of a finished library, program or service runs in PowerShell like its other commands. Before, it asked for a program called `python3`, which Windows doesn't have, so it always failed, also when the work was right.
- On Windows, the checks that Alysis finds in a project by itself run also when the tests lie in a subfolder, or when Python lies in a folder with a space. Before, they were written as macOS and Linux take them.
- When a project has a Python environment of its own (such as `.venv`) and `pytest` isn't found as a program, Alysis runs the project's tests with that environment. A check whose program or module is missing is reported as "could not run", not as failed tests.
- When Alysis had to stop for a true reason, such as a Git without a name, it could be sent back up to three times to check its work again, although it was right. A check that was given nothing to run no longer counts as a failed one, and `python -B -c` counts as the check it is.
- A check of a finished Python library also takes one whose name has letters outside English.
- After Alysis reads a settings file such as `.env`, its answers black out fewer ordinary numbers and words.
- When Alysis can't finish a task, its answer also says what it did, what it checked and what you can do, and no longer only what stood in the way.
- With an own Claude key, the newest Claude models keep what they thought in earlier steps and messages, and a step no longer needs a second request. Since 0.18.15, Claude refused each step's request once, and the model went on without its earlier thinking.
- The summary of failed tests names files with letters such as ä, ö or ü correctly.
- Claude Sonnet 5.6 can be chosen with your own Anthropic or OpenRouter key. It always thinks, and at a medium level unless you choose another. New connections still start with Sonnet 5.5.
- Working with settings files that hold passwords is more reliable.

### Permissions

- An app can make Permissions stricter while a reply runs (`session.setMode` with `during_turn`). The reply goes on with them from its next step: steps it hadn't started don't run, commands get their sandbox back after Full access, and helpers that may do more are stopped. Looser Permissions still count from the next message.

### Slow and busy computers

- A step with files that is stopped, by Stop or by closing the app, is shown as stopped instead of "Tool failed", and Alysis reads what became of the file.
- In a project with many files, each command goes sooner, above all on Windows: Alysis no longer looks up the real path of every file several times before and after it, and its look at each file takes half the processor time. A command that changes a file whose name begins or ends with a bracket or a quote is noticed too.
- A changed text, table or log no longer makes Alysis look through the whole project for tests. After a change to a program file, a slow computer goes on with the task while it looks, and Stop works at once.
- On Windows, the check of the bundled Git reads its files several at a time.
- A very large file in a project, such as a video, no longer holds up each step that names it or fills the memory. Undo leaves such a file alone, as before. Deleting many files in a large project is noted faster.

## 0.18.17 - 2026-12-30

### Work and Code

- Safety checks for commands on Windows are more thorough.
- Previews, links opened from the terminal and the jobs of `alysis server start` start in a safer way.

### PDFs

- Blacking out a place in a PDF is more thorough: in scans, in letters drawn by a font, in drawings that are moved or resized, and in notes, links, buttons and form answers. The rest of the page stays text that can be selected and searched, the page's small preview goes with it, and Alysis reads the new file again before it saves it.

## 0.18.16 - 2026-12-29

### Work and Code

- Every chat model is offered its tools up front: making pictures, web search, the browser and the other built-in tools. Once the built-in tools passed a fixed size, most of them waited behind the tool search (on Windows and macOS already before 0.18.15), so some models drew a picture with code instead of using your account's image models, or didn't search the web. The room for tools now grows with the model's window. Where tools still wait behind the search, pictures, web search, the browser and the file viewer stay up front.
- After making a picture, the model goes on with the task instead of making the same picture again.
- Work no longer runs the document check on a picture it made, which failed under every picture.
- A helper started without a name is told which helpers there are, so the model picks one instead of giving up.

### Pictures

- A large photo you ask to change is changed instead of failing: it is sent at most 2048 pixels on its longest side. A 16-bit grey scan keeps its greys instead of turning white.
- Pictures are made at most at the quality you set, and lower when you ask for a lower one. A model no longer picks a higher one by itself, and "auto" means your setting.

### Owls

- An owl no longer makes the same picture twice for one request.

## 0.18.15 - 2026-12-28

### Owls

- On a call, an owl answers in short sentences made to be spoken.
- An owl without a computer of its own no longer asks you to allow a command that could run nowhere. It is told so and goes on with its other tools.
- An owl's finished answer no longer gets lost when it looks at its answer once more and leaves it as it is, or writes nothing more. A chat or a routine then said it couldn't establish a result, although the work was done.
- A time with fractions of a second in a request, such as the one of a routine's run before, is no longer taken for a missing file, which cost one more model call.
- A routine with nothing to do or report on a day is no longer shown as failed.
- An owl looks at the list of computers it can work on without asking you. Choosing one still follows its approval level.
- An owl looks at your shared profile and the preferences it knows before it asks you something, follows the settings of its department, and knows when it has a mailbox of its own.
- An owl can get ready before your first message, so the first answer after Alysis starts comes sooner. It opens no chat and asks no model until you write.
- An owl that asks before it changes files makes a new PowerPoint, Word or Excel file without asking, as it already did for the files it hands over itself. Changing or replacing a file you already have still asks, and so does a rule of yours to be asked first.
- When the connection to the model is accepted and then closed, an owl says that the connection was interrupted. Before, it said after a few seconds that the model didn't answer in time.
- Word files an owl makes are A4, as its PDFs and the Word files of Work are. Before, they were US Letter.
- A file an owl saved just before Alysis closed gets its card once the owl goes on, and the owl doesn't make it again. This holds too when the owl finished its answer while Alysis was closing.
- An owl's Excel files get the number formats it gives beside the sheets, and a field in the wrong place is told its place. Before, the owl was told that such files can't have formats and passed that on.
- An owl on a ChatGPT account answers with its saved effort level also when the account's list of models can't be read for a moment. Before, it refused every message until its model menu was opened. A list that comes late is used as soon as it is there, and one that was read before is kept. When an owl's request can't start, the log now says why.
- When a PDF can't hold Arabic, Hebrew, Hindi or Thai text, an owl is told to make a Word file, which shows it correctly.
- Long and quiet work: an owl that thinks hard, writes a long file or runs a long step is no longer cut off after two minutes. When the network keeps dropping, it says so.
- An owl's answer is no longer lost because it mentions a folder, an ID or an error line, because its app carried out or refused a step itself, or because it answers from a table it loaded.
- A message with nine or ten pictures no longer fails, every photo a person can attach reaches the model, and a mislabelled or damaged picture no longer fails the whole message or ends the owl.
- A CSV too large for the quick reader is said to be too large, amounts with a decimal comma add up, and an owl is told why a PDF couldn't be made. An owl keeps the files of an earlier message and works in a folder of a dozen files or more.
- Searching past chats and saved memory finds words typed without their accents and phrases with quotes in them.
- A total in an owl's Excel file is a real formula, with its result saved beside it, and stays one when the owl changes the file. Before, the formula was written out as text, or the file took several tries.
- A file finished another way after a first try failed is no longer reported as not confirmed.
- When an owl's first way to write a document is refused and it makes the file another way, its answer and the file are shown. Before, the chat said the file couldn't be made.
- An owl can set the font size, color and alignment of the title, the headings and the text in a Word or PDF file when you ask, and keeps them when it changes a Word file. Before, it said it couldn't.
- An owl's answer is shown after it stopped its own background work.
- An owl's right answer is no longer replaced by "I couldn't verify the result" when a document step has a long file name or many search words. Greek and Chinese names ran into this first.
- When you change a request while an owl's background task is making the file, the new file is made instead of none, and a task corrects content that couldn't become the file.
- Check boxes, check marks, crosses and stars are drawn in PDFs an owl makes, so a checklist keeps them.
- An owl that mistakes background work for a task for another owl does the work, instead of asking which owl you mean.
- An owl can't save an Excel file whose formula points at an empty cell past the table or at itself; it is told which cell is wrong.
- In PDFs an owl makes, a table's columns are as wide as what they hold, so a number no longer takes as much room as a long note. In full tables, short words stay whole, also in Word.
- Bold and italic words show in Chinese, Japanese and Korean Word files and PDFs an owl makes. Before, the stars around them stayed in the text.
- Excel files an owl makes show the results of conditions, SUMIF, COUNTIF and date formulas in previews too, and an owl no longer makes a file twice because it holds a formula that only Excel works out.
- When you ask an owl for a file it already made, it points to the file's card instead of writing a second copy of it.
- An owl's answer that keeps track of what you told it, such as a cancelled booking and the new total, is shown. Before, "I couldn't verify the result" could stand in its place.
- An owl that finds nothing in its working folder also sees the names of the files it saved for you, so it no longer says that a file it made doesn't exist.
- When the internet drops for some seconds, for example while a laptop wakes up, an owl waits for it and finishes its answer. Before, it gave up within a second.
- Text files and CSV files saved in an older encoding, such as Greek Windows, can be read: Alysis is told that the text isn't UTF-8 and reads it again in the right one. An owl can use such a CSV for tables and totals.
- A CSV an owl makes for a spreadsheet with decimal commas opens in columns with real numbers.
- An owl no longer repeats its own internal check to you, and it knows which steps failed when it writes its answer.
- A question about one point of a long Word file, such as a contract, gets the right answer sooner: Alysis can look for words in it, as in a PDF. Before, it read parts of it and could say that a rule was not in the file.
- Lines on a PowerPoint slide can be added, removed or changed, for example one more point in a list. The other lines keep their look.
- An owl you once told no does the step when you ask for it again later. It still asks you first.
- An owl's reply no longer ends with an English "Not confirmed in this turn" line.
- Changing a Word, Excel, PowerPoint or PDF file no longer leaves a helper file behind, or asks you to allow one.
- A damaged PDF can no longer end Alysis when it looks at a page. Only that page can't be seen, and Alysis says so.
- A PDF joined from several files, or from chosen pages, keeps its links from page to page and its bookmarks, and what was hidden in a layer or a form field stays hidden. Before, the entries of a table of contents led nowhere, and nothing said so.
- On Linux, a program on your PATH whose files an installer linked to its own cache no longer stops every command and file step in the sandbox. Only that program is left out.
- Links in a Word file an owl makes are real links that open. Before, the address stood in the text in brackets.
- A web address written on its own in a Word file or PDF an owl makes can be clicked, and the items of a list in a PDF stand close together.
- A checklist in a Word file an owl makes has its boxes only, not a bullet and a box.
- Tables in new Word files have a shaded heading row and a little room around their text.
- When you ask an owl for larger text in a PDF, the text in its tables grows too. Before, tables stayed small.
- After an owl saves an Excel file, it answers with the file's own calculated figures. Before, it could name a total that it had worked out wrong.
- In PDFs an owl makes, an address, a checklist or a list keeps one line for each line written, and "[ ]" becomes a box, also in Word.
- In Word files an owl makes, the lines of an address stand together and paragraphs are one blank line apart, not two.
- An owl no longer says that it saved a file without putting the file in the chat, where you can open it.
- When a step fails, an owl does it again before it answers, instead of ending with "I will make it again".
- A Word file an owl makes has real italics, bullet lists and dividing lines. Before, their Markdown marks were printed in the page, and so were HTML tags in Word and PDF files.
- In a group, an owl's answer is checked against what the people asked, no longer against what other owls wrote.
- You can answer an owl's question with a folder, a file path or a piece of data. Before, the card said it couldn't be updated.
- An approval card always says what it is about. A tool without a title is named by its own name, a card about a file names that file wherever it is, and a step with neither shows what it would run or why it asks.
- "Don't ask again" holds for every run of an owl's routine, not only the run that asked. In Settings, a choice about a file is named by the file, not by the text of the change.
- An owl at Full access asks before deleting in a room too, as it does in its own chat.
- After you sign in again, or with another account, an open chat answers instead of refusing every message.
- An owl stopped by your weekly plan limit says so and when it resets, not that the AI is busy.
- Opening the app again right after closing it no longer loses what the owls were saving.
- An owl's browser stays open when a website freezes, never answers, crashes or asks about unsaved changes, and when a frame in a page freezes. Before, one such page closed the browser with all its tabs. The owl says why a site didn't open.
- Owls fill in date, time, colour and slider fields, and see what they typed in a form embedded in a page. Saving a PDF link or a slow download works, also after a long time of browsing.
- Stopping an owl in the middle of a step, a failed step, a link or a very large file no longer costs it the session's files and sign-ins.
- What a person types, pastes and clicks on an owl's computer arrives as they meant it, in every script, and taking control responds at once while a long command still runs.
- Files with long names, long or large-format PDFs, password-protected PDFs and slow Office files can be handed over from an owl's computer. A damaged document no longer closes the computer.
- A Cloud owl's computer keeps answering after its first few thousand steps, clears away files it has handed over, and starts again with its files after it lost its memory. Deleting an owl whose computer waits for a free place no longer hangs.
- After you press Deny, an owl takes no more steps and still tells you what it had already found, in its own chat, a group and a routine. The text it had prepared for a file you didn't let it save is written out in the answer. Its answer never says the step you declined was done.
- When an owl makes a Word or Excel file, or checks which tools it has, you now get its answer. Before, it could say it couldn't verify the result even though the file was made and attached.
- When Alysis's servers are busy for a moment, an owl waits up to three minutes and goes on by itself. Before, it gave up after about 15 seconds.
- When several owls start at once, as in a group, none of them says it can't start on its model because the list of models was busy for a second.
- A file an owl made and its answer are no longer lost because a later check of the file failed. When a file can't be made, the owl's answer still says what it has and why, and calendar (.ics), contact (.vcf), subtitle (.srt) and drawing (.svg) files can now be made.
- A card that asks before a step no longer puts a bare number in its question, as in "Data sql (20)?".
- The card for deleting or changing one of an owl's routines says which routine it is.
- The card for opening data says which file or link it opens, and the card for saving pictures of a document's pages names the document.
- After you deny a step, an owl's written answer is no longer held back because it also says that a file was not saved. A file it had finished before that and names in its answer is in the chat.

### PDFs, Office files and pictures

- Two versions of a long document whose lines come back again and again, such as lists of invoices, are compared at once. 30,000 such lines took 15 seconds.
- Words blacked out in a PDF are also gone from every hidden text that a screen reader says instead of the letters, on pages, in drawings and in notes. Some ways to write such a text were passed over. Long pages take no extra time for it.
- An Excel formula finds its sheet when an invisible character slipped into the sheet's name, or a plain apostrophe or dash stands for a special one. When no sheet fits, the message names the sheets there are. Before, it named the missing sheet with the invisible character in it, so the mistake couldn't be seen.
- In an Excel file, a cell written a1 counts as A1, and invisible characters inside a formula's functions and cells are left out. Before, the first was refused and cost another try, and with the second Excel could show #NAME? instead of a result.
- Excel: several areas, also from different sheets, are read in one step, and words or errors such as #REF! can be looked for in a whole workbook. Before, both were refused, and each sheet took a step of its own.
- Documents and pictures are found when their name has special spaces, quotes or dashes that Alysis writes as plain ones, such as every screenshot from a Mac or "Liste d’achats.docx". Before, the first try to read or change them failed.
- Words in a Word, Excel or PowerPoint file are found when the file has curly quotes, long dashes or special spaces where Alysis writes plain ones: "l'été", "don't", "2020-2024". Word puts such quotes in by itself. Before, the change was refused, and looking for the words found nothing. What stays the same keeps the file's own characters.
- Alysis turns a PDF into a Word or Excel file: text, headings, links and pictures, or its tables with numbers and dates that can be calculated with, also over hundreds of rows. What isn't certain, such as whether 1.234 is a thousand, stays as printed, and Alysis says so. When it reads a PDF with rows of figures, it is told this way at once, so that no row has to be typed again.
- When Alysis changes or makes a Word, Excel, PowerPoint or PDF file, it asks once the file is ready to be saved. Before, it asked for each try, also for those that then failed.
- Alysis blacks out a name or number in a PDF so that it is gone: from the text, links, notes, form fields, bookmarks, properties and attached texts, not only covered by a box. It reads the new file again before saving it, names other forms of the word that are still there, and leaves your file as it was.
- Alysis changes your own PDF without making it anew: it fills in forms, also printed ones, takes out, reorders and turns pages, and adds page numbers, stamps, your signature as a picture or a password. Links, bookmarks, fields and attached files stay, and it says so when a digital signature is no longer valid.
- When Alysis joins PDFs, it says that files attached to them don't come along.
- When Alysis makes an Excel file, it can give a column its number format or a heading its color apart from the contents. Before, that was refused and the whole file was written a second time.
- In a new Excel file, a last column with long notes is wide enough, wraps, and stays on the printed page. Before, a printout cut the notes in two and put the rest on extra pages. Text after a column of numbers has a small space before it.
- A new Excel file with Arabic or Hebrew headings starts at the right, and the header and footer of such a Word file do too.
- In a PDF, a long table starts right below its heading. Before, both moved to the next page and left the rest of the page empty.
- When Alysis writes a PDF in Arabic, Hebrew, Hindi or Thai, it is told how to get there: through a Word file. Before, it only heard that the PDF couldn't be made.
- Alysis can look at any page of a PDF, and closer at one part of it, for scans, drawings, tables and forms. Scanned pages are recognised even when a stamp or a page number is printed on them. Looking at pages no longer leaves pictures in the task folder.
- Turning a Word, Excel or PowerPoint file into pages, and working out its formulas, goes on for up to 10 minutes on a busy computer while it makes progress. Before, it was ended after 90 seconds and started over.
- The names in a ZIP archive show in their own letters when it was packed on Linux or a Mac, or on Windows in the encoding of its region. Before, Greek, Japanese or accented names were listed garbled. When Alysis reads an archive whose names other computers may show garbled, it is told how to pack it again.
- Alysis reads almost any file you give it: Word, Excel and PowerPoint, the old .doc, .xls and .ppt too, OpenDocument, RTF, emails (.eml and .msg) with the files attached to them, ZIP archives, web pages, and text in older encodings. What a file really holds decides, not its name.
- Excel files with hundreds of thousands of rows can be opened, searched and calculated in full. Before, the calculation of a sheet that is more than 20 MB when unpacked was refused.
- Alysis can read or search all documents of a folder in one step, such as 150 invoices. Every file is accounted for: those that are damaged, protected or scanned are named, and so are files that are there twice.
- Alysis compares two versions of a document word by word and lists every difference, however long they are, also a Word file with its PDF. Before, it compared them by reading one after the other.
- When a result is too long to show at once, the tool that reads the rest is there right away. Before, a model first had to search for it, and could answer from the beginning alone.
- A search in a very long file goes through all of it, and much faster. Before, it stopped after five million characters and could say that something isn't there when it is further on.
- When a file can't be read, Alysis says why and what helps: it is protected with a password, damaged, empty, a sound recording, or of a kind only its own program opens.
- After reading a long file, Alysis still sees how much of it is left, and which pages of a scan are pictures to look at. These notes were cut off with the rest of the text.
- Owls know when they see a long screenshot or a large scan smaller than it is, and how to look at a part of it closely, as Alysis does in every other chat.
- A photo of a kind that can't be opened, such as an iPhone's HEIC, is named as a photo, not as a video, with what helps: a copy as JPEG or PNG.
- PDFs and Office files can also be read when Alysis may only read. Before, it could not open them there at all.
- PowerPoint: speaker notes can be written, in new presentations and in ones you already have. Before, they came as a separate document.
- When Google refuses a Gemini key, because it was deleted, expired or mistyped, Alysis says that the key was rejected. Before, it said that Google had rejected the request.
- When the computer of a Cloud owl ends without finishing, its newest files are kept also when the folder holds a link. The link itself is left out.
- A PDF whose words are drawn out of turn, as LibreOffice does when a font lacks some letters, is read in the order the words stand in. Before, the amounts, dates and hyphens of a line could end up behind its text.
- The warning before a command deletes the project, a folder above it or your home folder now follows folder changes, variables and pipes. `cd .. && rm -rf *`, `rd/s/q .` and `Get-ChildItem | Remove-Item -Recurse` are caught, and `cd build && rm -rf *` no longer raises a false alarm.
- When a file changes, or a new one matches the command, while the question about a deleting command is open, nothing is deleted and Alysis asks again. Until now only its own delete tool did this.
- A PDF from the web that arrives too slowly is no longer described as too large, moving or deleting a link whose file is gone explains that, and a folder with too many files to search is named instead of ".".
- In "Approve for me", commands that publish, deploy or throw away uncommitted work are also recognised behind a condition, a variable, `timeout`, `npx` and the like, and for more tools: `uv`, Poetry, Maven, Gradle, .NET, `docker build --push` and `git checkout HEAD~1 file`.
- A search for a word with letters outside English names the text files that are saved in an older encoding, as Excel and many Windows programs write them. Until now such files looked as if they didn't have the word.
- A file written anew stays saved the way it was, as UTF-8 with its mark or as UTF-16, so that Excel and other Windows programs still show its letters. When the old encoding can't be told, Alysis learns that the file is UTF-8 now.
- The card for a command that deletes names every file that `del /s` takes from the folders below. It also describes deletes started with `Start-Process`, `start` or `[IO.File]::Delete((Resolve-Path …))`.
- Moving or copying a file into an existing folder, copying a whole folder and reading a folder now get an answer that says how to do it, instead of "Blocked a non-regular or hard-linked host file". A missing file is no longer called a refusal.
- A note that Alysis saved about the language of an earlier chat no longer makes it answer in that language when you write in another one, and such notes are no longer saved. A reply language you ask for is still remembered.
- Tests that ran in the sandbox after a change count as run. Before, Alysis repeated them, and could say that the tests closest to the change were not run.
- When a model sends a remark and its answer in one reply, a blank line stands between them. Before, the two ran together without a space.
- "Make three copies next to this file" no longer ends with Alysis asking for paths it wrote itself: the folder of a file you name also counts for new files beside it, and a refused note about the request does not stop the work.
- After a long document, Alysis no longer says in its next reply that a right answer it gave from that document was made up.
- When a long Word, Excel or text file is read in parts, each part now ends by saying how much is left. Before, a summary could say that the whole file was read when the last quarter was missing.
- A damaged picture among the ones attached to a message no longer blocks the whole answer. Alysis checks each picture to its end before sending it, mends one that only lost its last bytes, answers about the others and names the one it could not open.
- Word, Excel and PowerPoint files with macros (.docm, .xlsm, .pptm) can be read, changed and turned into pages. The macros stay as they are and never run. Before, Alysis refused these files, and a script in its place could lose the macros.
- Word: a document with tracked changes can be edited, and so can paragraphs beside a note, a picture, a field or an equation. Where Track Changes is on, what Alysis changes is recorded word by word and can be accepted or rejected in Word. The changes other people recorded stay theirs.
- Word: when a paragraph is given in new words, only the words that differ are written, so bold words, links and notes in the rest stay.
- When Alysis saves an Excel sheet as CSV, a date is written as 2026-06-05, a duration as 30:15:00 and yes or no as TRUE or FALSE. Before, dates came with a time nobody had entered, and durations as program text that no calculation could use.
- Word: when a paragraph or row is removed, its comment with the author, its note, the address of its link, its picture and the data of its chart leave the file with it. A paragraph with a picture, chart or note can be removed when the person asks for that; it is still refused otherwise.
- In a project whose Git attributes ask for Windows line endings, Alysis can change files with a patch. Before, every such patch was refused as not fitting. A patch for several files gives each its own line endings, and patches also work in a folder without a Git repository and in a linked worktree, whose repository the sandbox does not show.
- When a command that stages and commits in one go cannot write the repository, Alysis now learns in which form it can. Before, some models gave up and said that the project cannot be written to.
- Text in Word and PowerPoint files can be given a colour, a size, bold, italic, underline and an alignment, for a new file and for text that is already there. Before, a big red centered title in Word needed a script.
- The slices of a pie chart in Excel show only their share in programs other than Excel too, not every value and name.
- Charts, new sheets, column widths and print settings can be added to an existing Excel file, also one with charts or filters, and a table's column can be renamed. Before, Alysis needed Python for this or had to make the workbook again.
- After Alysis makes or changes a Word, Excel or PowerPoint file, the model now learns at once whether the formulas work and what they give. Before, it got back everything it had just written, cut off before that point, so it read and checked the file again and again. What this computer can do with documents and the guide of each format also reach it whole.
- Asked to correct a Word, Excel or PowerPoint file, Alysis now saves the change in that file. Before, it could only write a new file, so it made working copies in the person's folder, copied one back and deleted the rest, which took longer and could bring up permission cards for its own helper files. A document it made in the same conversation can be made again under the same name. A file that was changed meanwhile, or any other file, is still left as it is.
- A Word, Excel or PowerPoint file can be saved as a PDF that looks like it. Before, a model could write its text again and lose fonts, colors and pictures.
- A folder that holds only other folders no longer looks empty to Alysis: a listing names the folders whose files it does not show.
- A new Excel file whose title spans several columns is saved at the first try when the model fills up the title's row with empty cells.
- PowerPoint: several places in one text box or table cell can be changed in one edit, for example three figures in a list. Before, only one per text box was accepted.
- Excel: now and then an ordinary workbook was taken for one with special content, and merging cells or setting row heights in it was refused. This no longer happens.
- A reply no longer ends with the English line "Preserved verified checkpoint", a code and a path in Alysis's own data folder. Only a turn that was cut short still says, in plain words, where the last version that passed its checks is saved.
- Reading on in a saved long result works from any place in the text. A place in the middle of a Greek, Chinese or other multi-byte character was refused.
- Windows: a command's time limit now starts when the command does, not while the sandbox and PowerShell are still starting. On a busy computer a short command could end as "timed out" before it had begun. For the same reason a command waits up to two minutes, instead of its own limit, for another command that works in the same folder.
- Pages that the model provider's own web search found can be opened later in the chat. Before, opening one was refused as an unknown address, and a model could take that for a failed check and withdraw a right answer.
- A message no longer fails with "too many requests" when a busy account asks for a wait of seconds right after a request that was cut off after minutes.
- When a skill has no file by the name the agent asks for, the answer names the files it has.
- An API key is refused when you connect it whenever the provider says that the key is wrong, also with Gemini and Grok, which answer with the same status as for a malformed request. A good key is no longer refused because the account has no credit yet, may not use the model that is tried, or is used from a region the provider doesn't serve.
- `alysis profile models NAME` lists the models that a connection's server has. For Ollama and LM Studio, the ones that can chat and use tools come first.
- `alysis profile check` can try an endpoint before it is saved (`--protocol`, `--model`), and its JSON answer has a `reason`.
- When a ChatGPT plan or a provider doesn't offer the chosen model, Alysis says so and suggests another model. Before, it said that the request was refused and to try again.
- When the app has no folder of its own for results, a new file goes to the folder the task works in at once. Before, Alysis could need two more steps for it.
- Listing the files of a project with many installed packages takes a fraction of the time, and in a folder without Git the packages no longer push out the project's own files.
- A damaged picture in a folder, or one that a connected app or the browser sends, is named as damaged. Before, the message was an internal one, or the step broke off.
- A folder of a person named "build" or "dist" is shown in full when it holds only a few files. Before, Alysis could say that a file in it did not exist.
- On Linux, a list of files gives a project's folder its real name. Before, Alysis read a name that exists only inside its sandbox, and could write a link with it that opened nothing.
- With models that send their thinking back sealed, such as GPT-6 and Claude, a long task is no longer taken for several times its real length, called too long and shortened too early.
- Lists of files, searches and files that Alysis reads take less room in a chat: a usual list of files a third of before. Lists are sorted, and folders such as build or dist, which aren't opened by themselves, are named.
- When Alysis compares two files with a command before it has changed anything, for example to find double files, a difference between them no longer counts as a failed check under the answer.
- When Alysis runs several test commands in one line, that line is no longer remembered as the project's check, which could not run it again. The next single test run is.
- When a test program isn't installed or can't start, the line below the answer says that no test passed after the last change, no longer that a check failed.
- Passed tests count in more languages: PHPUnit, RSpec, Rake, Swift, Flutter, Bun, Deno, Jest, Vitest, Playwright, CTest and others, also when started through npx or bundle exec. In Bun projects Alysis runs the project's own test script, no longer Bun's test runner, and a check in a subfolder really runs.
- A short check written in one line of JavaScript with Node's assert counts like the same check in Python. When one of several checks is refused, the refusal says which one and what to do instead.
- When a first start of the tests couldn't load the program and the same tests ran and passed afterwards, the answer no longer says that a check failed and is still open.
- Told not to run the tests, Alysis asks itself once whether to run them, no longer twice, and the first good answer stays. The line below an answer that names the tests that didn't run no longer stands beside a second, vague one.
- In a folder without Git, looking at its Git state or changes no longer shows as a failed step, and no process starts for it.
- Files renamed after a pattern such as "note NNN.txt" no longer count as one missing file. Before, Alysis asked itself about that name several times, looked again after its answer, and could replace a good answer with a confusing one. Its first answer now stays when a last look changes nothing.
- On Mac and Linux, small Python checks no longer leave a folder named __pycache__ beside your files.
- In Approve for me, a harmless step you asked for is no longer refused when the automatic check contradicts itself; you get the card instead.
- A right result is no longer called unverified because a small check that failed before the change was written a little differently after it.
- Large files that hold the same lines again and again, such as long JSON files, no longer keep a chat waiting for half a minute when they are changed or their history is looked up.
- Small corrections in a text or web page are quicker: Alysis sees the changed lines in the edit's answer instead of reading the file again, and no longer runs a test before and after a change of wording.
- After Alysis was closed in the middle of a file change, a file is only put back if its copy still holds exactly what was there before. And where nobody can be asked, AGENTS.md, CLAUDE.md, skills and similar files stay as they are unless the run was started with --yes.
- On Windows, Alysis can create and change AGENTS.md, CLAUDE.md, `.claude` and skills in a project once the change is allowed. Before, it failed with "Access is denied", also after Allow. Commands still can't write them.
- A new list (CSV) that Alysis makes opens in Excel with the right letters: it is saved like the list it comes from, or marked as UTF-8.
- Searching a PDF or Word file for years or file numbers written as "2024,2025" looks for each of them.
- A long message without spaces, such as Thai or Chinese text or a very long link, no longer stops a chat for up to a minute before the first answer. The same goes for very long lines in the output of a failed test.
- On Windows, lists and texts that older programs saved in the computer's own encoding are read right the first time. Before, each was read twice. A file from another region is still read in the encoding that fits its words.
- Program code, versions and job titles are no longer hidden as if they were passwords in answers, changes and command output: `token = self.get_token()`, `max_tokens = 4096`, `tokenizers==0.19.1`, `Secretary: Maria`. Texts that could be a secret stay hidden, now also behind `==` and `=>`.
- When a check or a command fails with a long output, Alysis sees how the output ends as well as how it starts. Before, it saw only the start, missed the error itself and had to read the stored output again.
- When Alysis reads part of a long file, the part says that the file goes on and how large the whole file is. Before, a model could take the last line it was given for the end of a log. What it reads from a text file also reaches it whole, up to one stored page, so it no longer asks a second time for the rest of an ordinary file.
- When a command lists a folder, Alysis knows which names only the sandbox holds, such as `.git`, and doesn't tell you about folders you don't have.
- A chat knows the subfolders of its folder from the start. Before, it was told only the files beside them, so an answer such as which files are double could miss a whole folder without a word.
- A change to a Word, Excel, PowerPoint or PDF file that names no other file changes the file itself. Before, the step failed and was repeated.
- Alysis changes text files that older Windows programs saved, such as Greek, German, Russian or Japanese lists, itself and keeps their encoding, and saves a new file in such an encoding when it is asked for. Before, it could only read them and needed a script, with a question, for every change.
- Git commands that Alysis runs in the sandbox show file names in their own letters, unless you set `core.quotePath` yourself. Before, a Greek or Chinese name came back as number codes, and the next command didn't find the file.
- With Claude, a hint that Alysis gives the model in the middle of a task no longer makes the whole chat be read again.
- An Excel change can format a cell in several steps, as with a number format for a column and bold type for its last row, and a change that can't be read says where.
- "No files were changed in this turn." can be shown in the app's language: an app that names `no_files_changed` in `session.create.outcome_notes` gets it as data instead of the English line.
- With more tasks at once than the plan allows, a task now waits for the others however long they take, and Stop ends the wait at once. Before, it gave up after about two minutes and blamed the model provider.
- When a model checks a finished workbook, the pictures that come along show each sheet, not only the first pages of a long list.
- A new sheet with the same formula in many cells is written from one formula, as when filling down in Excel. Before, the model wrote out every cell, which took most of the time of such a task.
- The long rules for naming a task's files come only with the requests that need them, not with every one, and leave again once an owl has named them. Smaller models called that tool for nothing.
- When a chat holds more pages as pictures than its model takes, the earliest make room once, not again with the next question.
- When a sum or another formula ends up in an Excel file as plain text, Alysis is told which cells, so it writes real formulas before it answers; its own example for a new sheet had this mistake.
- Alysis's own notes about saved memory stay where they stood in a chat instead of moving along with its end, so providers can reuse the conversation in every step. With GPT models it was read again completely each time. A note that no longer holds is replaced at once.
- One PDF from several files: Word, Excel and PowerPoint files, PDFs and pictures are put one after another into one PDF, or chosen pages are taken out of one, with text that can still be selected and what was filled into forms.
- Word, Excel, PowerPoint and PDF tasks need fewer steps: the check of a finished file brings its first page pictures along, several places in one Word paragraph change in one go, and the example for Excel shows how to add a sheet.
- With Claude models, the results of the latest step are kept for the next request instead of being read again at full price, so long tasks answer sooner and use less of the plan.
- With an own Claude key, a task no longer ends when Claude refuses its earlier thinking because the tools or notes changed meanwhile.
- When a project has a test that already failed before a change, the answer names it once, as older. It used to add that the result is unverified, and a check that passes again counts now also when another command of the same step fails.
- When a test had already failed before a change, Alysis says so also if the earlier run had more on its line or another command was used afterwards. It used to say that the cause isn't known and spent another round on it.
- Reading a PDF with a page range past its end gives the pages there are, instead of an error and a second try.
- Checking a finished document no longer says "the artifact changed" when only the long file code was copied with a slip.
- Reading an empty file gives an empty text, instead of an error about a line past its end.
- On Windows, saving settings, memory, chats or a finished file no longer fails when a virus scanner, a backup or another program has the file open for a moment. Alysis tries again for half a second and only then reports the error.
- On Linux and macOS, commands in the sandbox start sooner on computers with many developer tools.
- Undo works for files with very long names, for example long Greek or Chinese titles.
- A file or folder whose name starts or ends with a space is no longer taken for the one without it, which could change or delete the wrong file.
- A file is found also when its name has special spaces, quotes or dashes, such as every screenshot from a Mac, which has a narrow space before AM or PM. Before, it was "not found" although the list showed it.
- A search with plain spaces, quotes or dashes also finds the special ones that texts have there: "3 €" with a no-break space, "l'été" with a curly apostrophe. Before, it silently found nothing.
- A line can be changed also when the file has no-break spaces, curly quotes or long dashes that Alysis took for plain ones, as French texts do before a colon or a euro sign. What the change leaves alone keeps those characters.
- A line with accented letters can also be changed in a file that stores each accent as a character of its own, as files from a Mac often do. Before, the change failed every time, although the line was there.
- Alysis can search in one file. Before, such a search always failed with "The recursive read scope could not be inspected", also for a folder that isn't there; now it says what was not found.
- When you ask for a commit on another branch and then to go back, the finished answer stands. Alysis saw no open change, checked once more and replaced its report with a short note.
- A command's result gives the model its output and leaves out the host's own records, which took more room than the output of an ordinary command
- Writing a Windows text file anew keeps its line endings, so only the changed lines count as changed and a batch file keeps working. Edits over several lines also work in files that mix line endings
- Searches and listings find files in folders such as "app/[id]", several file types at once ("*.{ts,tsx}") and names with accents from a Mac. "End of line" in a search also works in Windows files. Before, all of these silently found nothing
- Alysis' own Git status, diff and history show file names in their own letters instead of codes such as "\316\261".
- Commands on a computer without language settings, as when the app is opened from the desktop, know letters outside English: searches that ignore case find Greek or Cyrillic words, and messages show such names instead of number codes.
- A commit of all changes leaves out the files you ignore in every project (`core.excludesFile` or `~/.config/git/ignore`), such as `.DS_Store` or `.idea`. Git in the sandbox didn't know these rules on any system, so such files went into the history.
- In the terminal on Linux, a command can name the project by its full path. In the sandbox the project was only at `/workspace`, so `cd` to its real folder failed and Alysis had to try again.
- In the Linux sandbox, a commit carries the name and address from your Git settings, also those you keep for some folders only. Before, it failed or got a name made up by the model. On macOS, the settings for some folders count now too. If your settings ask for signed commits, a commit that can't be signed there fails instead of going in unsigned.
- In the Linux sandbox, Alysis can switch and create branches, merge, stash, amend, reset, tag, fetch and push when you allow it. Until now only `git add` and `git commit` worked there, and everything else failed after the approval too. Git's settings and remotes stay out of reach.
- In the app on Linux, Alysis can create and change AGENTS.md, CLAUDE.md, skills and similar files in a project again, which commands there can't.
- In "Approve for me", a change to AGENTS.md, CLAUDE.md or a skill is checked first, because later chats read it as instructions. What you ask for goes in without a question; a rule that comes from a file or a web page doesn't.

### Long chats and stopping

- What a host sends with a message can stay where it was sent, so the next request begins like the last one and more of a long chat comes from the provider's cache. When such a part changes, the outdated one leaves the chat. A reopened chat keeps the model's earlier reasoning too.
- A file you leave out when you send a stopped message again is no longer known to the model: not its text, not pictures of its pages, not what the stopped reply read or wrote about it.
- Stored long results and older messages are left out too: Alysis no longer finds in them what it read of a file you took out, or what came before you cleared the chat.
- A long text without spaces, such as encoded data, no longer holds Alysis up for minutes while passwords and keys in it are being hidden. The password in a database address is hidden too.
- The part of a reply seen before the connection was lost stays in the conversation too, so Alysis can answer questions about it, also after a restart. The model is told that such a reply, or one you stopped, is unfinished. Text that the model service refused or filtered is left out.
- After Alysis fixes code in a folder outside the task's own, the reply no longer ends with "not verified" because one of its checks was started without access to that folder. Such a check isn't started, and Alysis runs it with the access it needs.
- Tests that Alysis ran before a change now count as the state before it in every request of a chat. Until now this worked only for the first request that changed code. After that, the reply could say it can't tell whether the change broke a test, although the same tests had passed right before.
- When you ask Alysis to undo or remove something and a test fails because of that, the change stays and the reply names the test. Alysis is no longer told to make the test pass again first.
- What the tests around a change showed is said in plain words below the reply, without "blast radius" or capital letters, and once when two checks found the same thing. An app that knows these notes gets them as data and shows them in the person's language ([IDE protocol](ide_protocol.md)).
- On Windows, the request for a command that deletes a list of files written as `@('a.txt', 'b.txt')` names them too. Before, it said it couldn't tell which files.
- A finished answer is no longer dropped because the computer slept or its disk was busy for a moment while Alysis worked. A task now ends early only when another Alysis window really took it over.
- A chat that has grown longer than the model can read goes on even when the model can't write a proper summary of its older part. Before, every further message ended with the advice to type /compact. As long as each shortening makes the chat clearly smaller, Alysis goes on with it.
- A pasted text that is longer than the model can read keeps its beginning and its end, where the question usually stands, and Alysis can look up the rest. Before, only its first lines were left.
- When the model's service is down while a long chat is being shortened, Alysis says so after about two minutes and the chat stays as it was. Before, it could try for more than eight minutes.
- More model services are understood when they say that a chat is too long, so it is shortened instead of failing.
- A damaged list of waiting messages, memory, open question or sign-in in progress no longer ends every chat for good. The damaged file is kept beside its place under another name, and work goes on with a new one.
- A settings file that a crash cut short or emptied no longer stops the chats: the last settings that worked are used, and the damaged file is kept when settings are next saved.
- API keys can be saved again when the file that protects them is damaged.
- `mcp.json`, `hooks.json` and the permission rules are read when a Windows editor saved them with a byte order mark.
- When the disk is full, the app is told so instead of getting an unexpected internal error.
- When a damaged memory file was set aside, the memory settings and Alysis itself say so, with where the file is.

### Files, commands and model connections

- A Work task calls itself Alysis Work and a Code chat Alysis Code. Skills made of commands are offered only where commands can run.
- A very long command no longer holds up Alysis for seconds or minutes while the secrets in it are hidden.
- The preview of a page Alysis made loads again by itself within about two seconds when one of the files the page shows is changed. Before, you had to reload it to see the change.
- When a chat gets a new engine, it still knows the previews it started before, so they can be seen and stopped from the chat.
- The address of a preview is written with `localhost`, which every browser opens. Before, it could be `[::1]`.
- The address of a preview opens the only page of a folder, whatever the page is called. Before, a folder without `index.html` showed an error page.
- A chat has one preview of a folder: asking for it again gives the address it already has. Before, each time started another one.
- On a Mac, previews start also when Alysis was installed without a developer's signature, for example with uv. Before, they ended after ten seconds. On Windows, a port another program uses is named as taken.
- A preview that is asked for a port another program uses says so, also when that program uses only one of this computer's two local addresses. Before, it could start beside it, and its address opened the other program's page.
- On a Mac, npm and Node from Homebrew run in sandboxed commands also when they use OpenSSL 4 or another version than 3. Before, they ended with an OpenSSL configuration error.
- The Ruby that comes with macOS, and its gem command, run in sandboxed commands.
- On a Mac, Alysis is no longer told two opposite things about joining several Git commands, and its start instructions are shorter.
- A long AGENTS.md, CLAUDE.md or CONVENTIONS.md is used from its start, and the model is told to read the rest. Before, files over 24,000 characters together were left out from the first one that didn't fit.
- AGENTS.md and skills saved by Windows programs (UTF-16 or with a byte order mark) are read, and one instruction file under two names counts once.
- Skills written for other agents load when their description or argument hint holds a colon or brackets.
- A damaged `.alysis/extensions.json` in a project no longer stops every chat there. Your own plugins count, and a note says why.
- On Linux, a server or other program that Alysis starts in the sandbox goes on after the reply, as it says. Before, it ended with the reply.
- A command that is stopped at its time limit ends with everything it started, also on Linux, so a server it left behind no longer holds its port.
- A background command that prints without pause no longer slows the rest of the task down.
- `session.terminals.list` gives each background program's address on this computer, once it answers there, and lists the session's workspace previews; `session.terminals.kill` stops a preview too. The app shows what still runs after a reply. See [IDE protocol](ide_protocol.md#sessionterminalslist).
- When a chat or the app closes, every program Alysis started is told to stop at once. Before, one that was slow to end could leave the others running.
- A local preview ends when the app or editor that started it is closed, and a taken port is named instead of a cut-off error.
- On Linux, commands and file tools work in a project where one file has several names inside it (hard links, as from a package manager with its store in the project). Before, one such file stopped all of them. When another name lies outside the project, the message now says which file it is and what to do.
- Security for projects you download and files you attach is improved.
- Undo no longer takes back what you changed yourself, between two messages or while Alysis worked. In a file you both changed it undoes Alysis's part. Only where your change is on top of Alysis's does it leave the file as it is, and names it, as it does with a file too large for a restore point and with a repository inside the project, such as a submodule. Before, your own lines were removed as well.
- With two chats at work in one project, undo in one leaves alone what the other wrote. Before, everything that changed while a command ran counted as that command's.
- Undo and redo can be limited to some of the files, and tell beforehand which ones changed while a command ran, were edited since or stay as they are.
- After a message that changed no file, the changes of the message before can still be undone.
- What you change in a file while Alysis works, after it wrote that file, stays too: Undo leaves the file as it is, names it, and undoes Alysis's changes to the other files.
- Undo works in projects with line-ending rules or Git LFS, which it always refused before.
- A hooks file that links out of the project no longer stops every chat there.
- A chat opens in any folder the person chose, however many files it holds, and stays open while a task fills its folder. Before, a plain folder with twelve or more files or folders in it, such as Documents or a folder of invoices, was refused. The home folder and a whole disk are still refused.
- One bad entry in a project's `.alysis/mcp.json` no longer keeps every chat in that project from starting. An entry for a tool server you don't have is left out. A server whose entry can't be applied stays off in that project. Alysis names the file and the server. The same goes for a mistake in one server of your own `mcp.json`: that server stays off, the others work.
- Settings files that a Windows program saved with a UTF-8 mark at the start are read: `mcp.json`, hooks, project plugins and permission rules. Before, tool servers and hooks stopped every chat, and permission rules refused every action.
- The engine says that it takes notes from the app beside a message (`features.host_context`), so the app can tell Alysis which connected plugins are missing.
- The GitHub plugin works with an account that a company manages. The names of such accounts end in an underscore and the company's short code (`mona-cat_octo`), which the engine took for an invalid name, so no GitHub step ran.
- A folder beside the skills that isn't a skill no longer counts as a broken one. Folders in which other tools keep groups of downloaded skills, and hidden ones such as `.git`, showed as "SKILL.md is missing" on a computer where nothing was wrong. A visible folder without a `SKILL.md` in Alysis's own skill folders is still reported.
- A slow model gets the time it needs. After a silence that lasted longer than Alysis waits, the next try waits five times longer, and a model on your own computer or network gets 15 minutes from the start. Before, a model that needed more than a minute for its first word was cut off each time and never answered. A time you set yourself is kept.
- When the network goes away in the middle of a task, Alysis keeps trying for three minutes instead of seven seconds, so a Wi-Fi change no longer ends the task. A new chat also waits that long when the computer has no network; an address that doesn't exist is still reported within seconds.
- An owl waits just as long for the network to come back. Before, it gave up within a second.
- A request that got lost on the way to a model no longer makes the next lost one cost five minutes, and an owl whose model needs longer than two minutes is no longer ended before the model can answer or be asked again.
- A model service that only keeps the connection open, without ever answering, is given up on in every format. With Anthropic's and Gemini's, Alysis waited without end.
- After the computer slept, a request whose connection is gone is sent again within seconds. A model on the same computer goes on where it was.
- The log of a failed task says when a model didn't answer in time, when its answer couldn't be read and when a used-up limit is free again, so the app can say so.
- A damaged answer from a model service is asked for again at most twice, whichever service it is, and the message then says that the answer couldn't be read. Before, some services were asked seven times over two minutes and the message blamed the internet, and others were never asked again.
- A model that only writes tool calls nobody can read no longer keeps a task going without end. After eight in a row, Alysis stops and says what was done.
- A plugin call that worked is no longer reported as failed when the plugin's server writes `null` for "no error".
- A reviewer model chosen in Settings no longer makes every check fail in a chat on another connection that doesn't offer it: the chat's own model reviews there, as it does when none is chosen.
- When the disk takes no writes at all, opening a chat, or changing a plugin or skill in the app, says so instead of "unexpected internal error".
- When an API key can't be saved, the message says why, such as a full disk. The key you had before stays.
- On Linux, commands in the desktop app and in projects with further folders no longer leave empty `AGENTS.md`, `CLAUDE.md`, `.git`, `.claude` and similar entries in the project. `git init` and the first `git add -A` work there, and the empty files no longer end up in commits.
- On Windows, Alysis no longer leaves empty files and folders such as `.git`, `.claude` or `AGENTS.md` in a project when it is ended by force just as a command starts. The next start takes them away. One that has something in it stays.

### Slow and busy computers

- On a slow computer, undo no longer stops working for a chat or project after a restore point was interrupted.
- A finished answer is no longer shown as failed when its restore point can't be saved, and chats in one project no longer hold each other up.
- In big projects on slow computers, Alysis waits for the first restore point instead of giving up on changing files.
- Saving a restore point starts Git less often: 10 times instead of 15 for the first one, and no longer once more for each deleted file. Each start takes long on a busy Windows computer.
- On Windows, listing a folder, searching and running a command no longer read all files of the bundled Git again each time. They are checked once, and nobody can change them while Alysis runs.
- On Windows, each step with files, such as listing, reading, searching and changing them, starts faster, above all while the computer is busy: its program finds what it needs in one file instead of about a hundred.
- A saved chat opens sooner after a start: the list of your connected apps is fetched while Alysis is still loading, and a long chat's log is read less often.
- An app that shows an owl's models can read the list without opening a chat (`_alysis/models/list`), so that no longer slows down the owl's own start.
- On Windows, Alysis answers sooner after a start: its engine finds most of what it loads in one file instead of about seven hundred.

### Approvals

- A project can't run a command by bringing its own `.alysis/hooks.local.json`: the file needs your trust once, like `.alysis/hooks.json`. If you wrote one by hand, run `alysis hooks trust --layer local`, or save it once in the app under Customize > Hooks. A hooks file that links out of the project no longer stops every chat there.
- A hook that answers `ask` really asks you before the tool runs, in every access mode. Before, the tool ran.
- A hook that takes too long is ended with everything it started, and you're told that it didn't finish.
- A hook can add up to 24,000 characters to a chat, so one that prints far more no longer fills the model's context.

### Models and connections

- Alysis asks for your account's list of models once every few minutes, not again in each owl's engine and at each look at the account. Owls that start together share one answer. After signing in again or changing plan the list is asked for anew.

## 0.18.14 - 2026-12-27

### Permissions

- A script that a command writes and then runs, in the same line or later, is read for files it deletes again, so the request says that some files may be deleted. In 0.18.12 and 0.18.13 a script run with `&& bash` on its own line, behind `env`, `timeout`, `exec`, `nice` or `sudo -u`, a Makefile run by `make` and a Git hook brought no such word. A text that is only written to a file still brings none.
- The request before files are deleted names the right ones in more cases: names in braces, files moved just before, variables, `eval`, deletes through .NET, and many PowerShell commands. When a loop deletes another file each time, the request says so instead of naming only the first one.
- The request about a file that can hold passwords says where it is copied to and what else changes. A command that reads such a file through a wildcard asks first too. Everyday wildcards still don't.
- What else a command runs is no longer hidden behind a password or key in it, and the request says when a part of the command is hidden.
- "Ask if risky" checks the whole command, knows the folder it starts in, goes on deciding in a long chat and can check two helpers' steps at the same time. A file attached to a message no longer speaks for the person who attached it. After several refused steps in a row, the request says that the check couldn't decide.
- "Allow for this chat" for a command holds in the folder it was given for.
- With "Ask first", a command that normally only looks, such as `sort` or `tree`, asks when it would write a file, start a program or send something to another server. Git asks first when it is pointed at another repository, or runs in a folder that only looks like one.
- Hooks in a project's `hooks.local.json` now run only after you have trusted the file, like those in `hooks.json`. If you wrote one by hand, trust it once: open it under Settings > Customization > Hooks and save it, or run `alysis hooks trust --layer local`.
- A project can't switch your own skills off or on, hide them, or use its own text under the name of one of them. A built-in skill that was switched off for one project has to be switched off once more.

### Undo

- "Undo last file changes" keeps what you wrote in the same file yourself, and also takes back what an interrupted reply wrote.
- Undo and redo work on USB sticks and network folders, beside a Windows junction, an open Office file or a growing log, with read-only files, and with file names in other capitals or with accents. A file stays as private as it was.
- Two chats that start changing a new project at the same moment both get their restore points. The first one of a large project takes less than half as long, and thousands of new files no longer end undo for the rest of a chat.

### Office files and pictures

- Excel: workbooks with up to 255 sheets can be read and edited, and the open cells of a protected form can be filled in.
- Excel: a new row says which totals, charts and lists still leave it out. A date written over a note or a text date is a date, and postcodes keep their leading zeros when a sheet is read or saved as CSV.
- Excel: newer functions such as XLOOKUP no longer make a good workbook fail its check, and only openpyxl's own notices count as lost content, so good workbooks are no longer refused at random. Text in a merged line below a table no longer damages the table.
- Word: removing empty lines says when a page break went with them. PowerPoint: a slide folded up in the outline view can be removed.
- A phone's photo in full resolution, a turned one and a GIF can be changed, and Stop ends a turn at once while a picture is being drawn.
- A chat or helper with a connection of its own draws with the account's own key again, and that key goes to no other provider.

### Commands, search and the web

- Small fixes for projects you open and for messages with attached files.
- On Windows with Full access, a command of several lines no longer counts as done after its first line.
- A server that a background command started ends when it is stopped or the chat closes. After a crash on a Mac, leftover processes go at the next start.
- A check that runs into its time limit shows what it printed last, not only first. Waiting for your answer no longer counts as a tool's own time in runs with a time limit.
- A search finds what is in `.github` and other folders with a leading dot, and the end of a line in files with Windows line endings. It no longer hangs on a file with one very long line.
- Names of changed files are read in any language, and who wrote a line is shown for people with several names. Commits in a sandbox no longer leave Git's upkeep lock behind.
- A web page can't send the agent on to this computer or a private network, and a key for a search service doesn't go along to another site.
- One website that can't be reached no longer ends reading the web for the rest of the task. A search that the search sites refused is no longer passed off as one without results.

### Long chats

- A chat with your own Anthropic key goes on when the provider refuses thinking from earlier in the conversation.
- After a restart, a chat keeps what it wrote in files next to a password or key, and goes on after a reply that was cut off while the model was still thinking.
- A chat opened again no longer sends the model one more copy of its past each time. On a model with a small context window, a long chat answers again after it is reopened, and one with many pictures opens in less than half the time.
- Half an emoji, a file name in an older encoding or a number that isn't JSON no longer stops a chat. A long pasted page, a long key or a long text without spaces no longer holds it up.
- After a change of permissions, model or settings, a chat still finds its skills and can make pictures.
- A skill added, switched on or switched off during a conversation counts at once, and an agent gets a skill's instructions to their end.

### Passwords and links

- You can write about a password or share a link, such as "My wifi password: currently it is too easy". Passwords and keys that Alysis recognizes still stay out of the chat, also when they are listed over several lines.
- An answer that holds a key or a password shows without it instead of being lost.

### Owls

- An owl's finished answer reaches you also after work on its own computer, after a change that the app itself confirmed, in routines and in work that another owl handed on, when it quotes an error, and when it hit the length limit. When a step may have gone through, the owl looks, or says that it doesn't know.
- An owl deals with an email as a capable person would, and asks when it isn't sure. It hears of invitations, knows where an email asks for its answer, and never reports an email that went out as failed.
- An owl's approval cards can be shown in the app's language: their fixed words come with keys that an Owls version which asks for them shows in your language. Names, files and commands stay exactly as given, and hidden signs can't make a name read as another one. Cards, notes and task names an owl writes itself follow the language of your latest message.
- A question left open while the computer slept ends when its card says so.
- An owl asks before a picture only when one of your rules is about it.
- An owl can write and read files with barcodes, phone numbers and bank account numbers, and reads an attached CSV whatever its name is. Card numbers, keys and passwords are still refused.
- An owl whose model isn't available to you says so and offers another one. One that waited at its plan's limit of requests is no longer stopped while the model still answers.
- When an owl's work fails, the main owl's short look at it no longer shows as a lost connection if its answer, or its own failure, comes at once.
- Typing into an owl's computer arrives as typed on any keyboard layout.

## 0.18.13 - 2026-12-26

### Pictures

- A picture is the result of the request that asked for it. Before, every picture made in a chat or by an owl was followed by a reminder that nothing had changed: one more round with the model, about ten seconds, and an owl that went looking for proof could end under its finished picture with "I couldn't complete this step".

## 0.18.12 - 2026-12-25

### PDFs, Office files and pictures

- Alysis reads PDFs of any page count up to 50 MiB. It takes a page range, says which pages come next, and gives page images for scanned pages. Reading also works on Windows, where it always failed before.
- Text in PDF forms and notes, words split at a line's end, and Hebrew and Arabic pages are read as printed. Landscape, cropped and poster-size pages can be previewed and checked.
- A PDF, Office file or picture attached from outside the task's folder can be read directly. Alysis asks once for its folder.
- Password-protected, older-format, empty and damaged Office files get an explanation instead of "File is not a zip file".
- Word: form answers, ticks, footnotes, comments, headers, tracked moves, equations and joined phone numbers are read as written, and right-to-left text reads correctly in new documents.
- Excel: whole-column formulas, IFS, TEXTJOIN and similar functions, and sheets named like a year or a cell work. Dates are real dates, and the check says when a column is too narrow to show its values.
- PowerPoint: speaker notes, grouped shapes and chart numbers are read. Presentations with a placeholder that has no position open, and phone photos appear upright.
- Changing text in a presentation whose slides another program had reordered no longer writes the change over another slide.
- PowerPoint: slides can be added in the look of an existing one, moved and removed, in decks of up to 300 slides.
- Word: paragraphs and table rows can be added and removed in the document's own look, and text beside links, bookmarks, comments and tabs can be changed.
- Word: reading a document says which table, row and cell each paragraph is in, and an edit says where a new row or paragraph went, so a row meant for the end of a table no longer lands in the middle unnoticed.
- Word, Excel and PowerPoint: when a model copies a file's checksum with a slip, it is told so and given the right one. Before, it was told that the file had changed and could give up on the edit.
- Excel: workbooks saved by Excel, with their charts, filters, links and conditional colours, can be edited while everything else in them stays as it was. A new column or row can be filled down in the look of its neighbour.
- Excel: filling a column or changing many cells of a long sheet takes a second or two instead of minutes.
- Excel: a row added directly below a table joins it, so its totals and filters include the row.
- Excel: a row of totals written directly below a table stays outside it, when it is a formula over the table's cells, so nothing is counted twice, and the result of the edit names it. A share of the total or a rank is a row like any other. A change of look only keeps every saved result, also of functions that the calculator here doesn't know. Such a function no longer counts as a mistake or as 0 inside IFERROR: the results are left for the person's own program to work out.
- Word: a paragraph or row that also holds a picture, a footnote or part of a table of contents is not removed unseen; a whole table of contents or commented passage can go in one edit. New words on a link say that its address stays. PowerPoint: the chart data and files of a removed slide leave the file with it.
- Excel: names given to cells work in the formula check and in new formulas, and formulas with table columns and formulas that Excel shares between cells are calculated too. Formulas the check can't take, such as array formulas, are reported as not checked instead of failed, so models no longer rewrite correct ones.
- Excel: when part of a sheet is read, every value comes with its column letter, so formulas no longer land one column too far. After an edit, formulas that calculate with text and a new column that leaves an empty one before it are pointed out to the model.
- Reading a Word, Excel or PowerPoint file, or part of a sheet, shows how to change it, so more models use the editor that keeps the rest of the file instead of rewriting it by hand.
- After a long command, the model sees the command's output and errors instead of its own command repeated, so it corrects a failed script at once.
- When an account is busy and the model service says how soon to try again, a chat tries again then, for up to 3 minutes. Before, its pauses grew past a minute, so it could give up while other chats on the same account went on.
- Excel: any part of a long sheet can be read, and a new workbook can take all rows of an existing one. Workbooks that leave out cell references or claim a million rows open.
- Long PDFs can be searched for a word, which returns the pages it is on.
- A search in a PDF also finds words split at a line's end and names the pages where a word is spelled without its accents. Ranges, phone numbers and percentages in Arabic lines read the right way round; beside a Latin word on the same line, which way is meant can stay unclear.
- Adding a row to an Excel file with very long names in its formulas no longer takes minutes, and changing a small picture that is mostly colour profile ends.
- In new Word files, text below a table keeps a little space from it, and two tables in a row stay two. Arabic and Hebrew files write the reading direction where Word's format has it.
- Slide titles in new PowerPoint files are real titles, so that the outline and screen readers find them. Before, they were plain text boxes.
- A task run from the command line no longer ends with "Not verified" because a file it only deleted, searched or gave to Git was taken for a failed check, or because its new script failed before it was corrected.
- New Excel sheets print on A4, as new Word files and PDFs do, or on Letter when asked for. Before, a wide sheet or one with a chart printed on US Letter everywhere.
- Page pictures of a checked document no longer go into your Git commits, and helper files are removed or named.
- When Alysis makes up a name for a Git commit because the computer has none, it is asked to tell you.
- A new Excel sheet takes column widths by letter too, and a merge without content is named when it is refused.
- On Windows, what a Python program prints keeps every letter outside the sandbox too.
- On Windows, a commit that names its author with `-c user.name` or has a message of several lines is no longer refused in the sandbox.
- The print area of a new Excel sheet can take in the chart beside the table, and no chart in it is cut.
- A result is no longer called unverified because a script stopped by its own mistake before Alysis corrected it, and a failed check typed as a here-document is settled when it passes later.
- Searching files, chats and memories finds a word by the plain letters people type for it: "Lodz" finds "Łódź", "ısparta" finds "ISPARTA".
- Changing a cell of an Excel file on a computer without LibreOffice keeps the saved results of the formulas that have nothing to do with it.
- On Windows, saving a task without a project in Git works: `git init` and `git clone` failed there halfway. A `git init` that fails leaves no half-made `.git` behind.
- Without LibreOffice, Excel files that Work makes or changes keep the results of everyday formulas, so a preview in mail or on a phone shows the totals. The answer names formulas left without a result. Fractions that differ only past the 15th digit, as 0.1 + 0.2 and 0.3, count as equal, as in Excel; owls' files gain that too.
- A check written over several lines (`python -c` or a here-document with an `assert`) counts as a check, and a check that did not run says so.
- Passwords that look like program code, stand in settings files, behind `or` or as the default of a call are hidden in what Alysis shows; program code stays readable.
- A password in program code is hidden in logs and reports also where a type stands before it, as in `password: str = "…"`.
- A command that never stops printing no longer fills the memory of the computer until Alysis is ended. The start and the end of very long output are kept, and the model sees how much was left out between them.
- A chat goes on after more or larger pictures than one request may carry: the oldest are left out with a note, and large ones are made smaller. A picture the model can't take, or a passing server error, no longer ends the chat.
- One unreadable picture among several is found and left out alone, and a single photo keeps its detail instead of being shrunk to a tenth of what a request may carry.
- Owls make pictures again with the person's Alysis plan, and can change one: a picture they made or one the person sent. On an Alysis Cloud server every picture request failed. The picture shows in the chat as soon as it is made, with one line under it in the language of the latest message. At Ask first an owl draws without a card, unless the person's own rule says to ask.
- Work, Code and the terminal can change a picture too: one Alysis made, one in the project or one attached to the message. The result is a new file, and the picture itself stays as it is. The question before a picture is about writing a file.

### Long chats and stopping

- Shortening a long chat no longer fails because the summary request is itself too long, never drops the message being answered, and stops at once when asked.
- Switching to a smaller model shortens the chat to fit it. A chat that is still too long says so and what to do.
- The part of a reply seen before Stop stays in the conversation, and a message typed while Alysis waits for an answer is read at once.
- Stop ends a turn at once while it waits for a slow page or web search.
- After Deny, the answer comes at once, however long the declined document is. Before, one that names a changed file thousands of times took minutes. Stop in a chat that was just shortened no longer repeats words from earlier in it.
- A model answer that can't be read is called that, not a network problem, and a time limit at the model's service no longer shortens the chat as if it were too long.
- A chat that goes on in a new engine, as after Stop or when the app was closed, keeps the tools it had looked up. Before, a model asked to start a server again could lack the tool that keeps one running, and started it over and over as a command that was stopped at its time limit.
- A command that never ends, such as a server, is no longer started over and over: after two time-outs it is started again only with a longer limit than before or after a file changed or you answered or wrote something, and a task that does nothing else ends with a reply. Before, trying it with another limit counted as a new command, so a task could go on like this for as long as you let it.
- The automatic approval check is told clearly that needing access to a folder outside the task is not by itself a reason to ask you. What it may approve is unchanged.
- When you name a file outside the task's folder, the automatic approval check lets Alysis read the folder that directly holds it, with its subfolders, until your next message. Before, it sometimes asked you and sometimes not. A wider or different folder, and unneeded write access, are not covered.
- The request for reading a file that can hold passwords or keys is described to the app as reading. Before, it was described as a change to the file.
- When Alysis notes the size and date of a file you named, to see later whether it was saved, the automatic approval check no longer asks you only because it couldn't look into the file itself.
- When you ask Alysis to check with you before it touches files outside the task's folder, the automatic approval check is now told which files lie outside. Before, it sometimes took the folder of the file you named for the task's folder and didn't ask. A question you already answered counts as asked, for what you allowed, and a wish about deleting no longer brings a card for only listing files.
- Asking Alysis for a question about something it needs to know, such as a file name or a colour, no longer makes the automatic approval check ask you about every later change in that chat. When you do want to be asked before a kind of step, the check keeps to that more reliably, also when you name the exact file later.
- A card for a file outside the project names that file with its full path. Before, it had only the file's name, which looked like a file in the project, and allowing a step "for this chat" or by a rule could also count for a file of the same name in another folder.
- In the terminal on Windows, the choice to allow deleting in a folder for the rest of the session is no longer offered for a folder outside the project.
- A long text saved to a file outside the task's folder, or a long list of files deleted there, is shown whole on its card. Before, anything over about 3,500 characters was refused. In the full-screen terminal, Page Up and Page Down go through a request that doesn't fit.
- Alysis no longer asks for access for a command that it then refuses because of the folder the command starts in.
- When a command would delete files and you are asked about it, the request says so: which files, how many, in which folder, and that they can't be brought back. This includes a request for access to a folder, which is approved together with its command. This also works for a command that picks the files by their names. Where the names can't be known beforehand, it says which folder some files are deleted from and how many are in it, and never that the folder itself goes. In a command that changes folder, each file is named in the folder its delete runs in, and where that depends on something only known later, the request says that the folder isn't certain. That holds for a delete in a function too. Comments and texts that a command only writes are not taken for commands, and a list that can't name everything says so. Such a command is asked about each time.
- A question that Alysis asks in Work and Code waits until you answer it, also hours or days later, instead of ending after a minute. You can still write a message instead: that closes the question, and Alysis goes on with what you wrote. A task that starts with nobody there still goes on by itself after a minute without an answer.
- In Ask if risky, a person who asks to approve a kind of action themselves, such as every file change, gets the permission card for it. Before, the automatic check could allow it because the work itself had been asked for.
- The line below a reply that says its result is open, such as "Not verified: required or observed checks failed.", can be shown by the app in its own language. Other apps and the terminal show it as before.
- That line is there once and names what is still open: what the request asks for and the turn didn't show, or a code change that no test confirmed. Before, a general line and a second, English one could stand below the same reply.
- A file outside the task's folder that a command created or changed at the place you named counts as done. Before, the reply could call it not confirmed although it was there. This also holds on a busy computer, where the look at the file could run out of time.
- On Windows, a change to your own Word, Excel or PowerPoint file outside the task's folder is saved there when you ask for that. Before, Alysis could be led to a copy command that doesn't work on Windows, ask twice for nothing and then leave your file as it was.
- A program that merely failed, such as a copy, is no longer counted as a failed check on Windows, and the line below the reply also names a requested file that is missing when a check failed.
- The check of a finished Word, Excel, PowerPoint or PDF file also takes a file outside the task's folder, with the same access as reading it.
- In Ask first, making a new file outside the task's folder takes one permission card instead of four. The card shows the full path, the folder and the whole text, and covers only that file. Changing a file that already exists still asks as before, but once you allowed the change, Alysis reads that same file back without another card, as long as nobody else changed it and until your next message. Files with passwords or keys are not covered.
- In Ask first, deleting files outside the task's folder takes one permission card instead of two. The card names each file and says it will be deleted. If one of them changes while the card is open, Alysis asks again.
- In Full access, Alysis opens, searches, changes, copies, moves and deletes files outside the task's folder directly, without asking, as commands already could there. Before, its file tools refused them, and it sometimes gave up. Alysis's own data, folders with keys, `.git` and agent settings, and whatever a deny rule covers stay closed to them, also when a step names several files; a search of an outside folder leaves folders with keys out and says so. Commands in Full access can still reach those places. With the sandbox kept on in Full access, nothing changes.
- A folder that holds links to other folders, as Documents does on Windows, can be listed and searched, and its files opened and changed. What lies behind a link, and in a file that also exists under another name (as in many code projects), is left out of a search, and the answer names both. Before, one of them anywhere inside had the whole folder refused. Listing the files directly in a folder no longer looks through everything below it. A command still can't be given such a folder, and the model is told which tools can use it.
- A chat reopens after a crash or with damaged bytes in its log, with its messages in place. Clearing a chat keeps Alysis's instructions and stays cleared.

### Search and web pages

- Pages in Greek, Japanese, Chinese, Russian and other older encodings are readable, code keeps its indentation, and the whole text is returned. A page that can't be read says so.
- A web search limited to a site works however the site is written, and one search without hits no longer changes the search engine for the whole chat.
- When no search site can be reached, web search says so instead of reporting no results.
- File search finds folder patterns such as `src/**/*.py` and accented words however their accents are stored, and no longer skips large files or stalls on them.

### Files, commands and model connections

- Editing a file keeps its encoding, its line endings and every line the edit did not name. A write that arrives without its text no longer empties the file, and deleting a link leaves its target.
- Undo works in a project that has another Git repository inside it.
- On a very busy computer, reading, saving and commands no longer give up after a fixed time: a file step goes on while it is getting somewhere, for up to 5 minutes, and stops when it is stuck or you press Stop. A file step that was stopped half-way puts the original back and says whether anything was saved. This also happens when Alysis itself was closed in the middle. What someone else has written in the file since is never replaced: the version from before is kept beside it, and Alysis says where.
- Pressing Stop while Alysis saves a file no longer leaves things behind in your folder. When the app closes the engine before it has tidied up, the next one removes the copy of the file, and on Windows the empty folders and files such as `.git` and `CLAUDE.md` that protect the project while a step runs. If your file was still under another name, it gets its own name back. On Windows, empty entries left by an earlier version go too; anything with content in it, or made at another time, stays.
- Changing a line no longer fails when the model gives the old text without the line break at its end, and a model that copied the line's number along with its text is told so.
- On Windows, commands in a Work task can delete, move and rename files in the task's own folder. Before, they ended with "Access is denied", so helper files stayed behind.
- On Windows, file names and text in every alphabet arrive intact from commands. Before, letters that the computer's old console code page lacks, such as Greek or Chinese ones on an English Windows, came back as question marks. A command started in your own terminal without the sandbox still uses the terminal's setting.
- On Windows, commands start sooner: the PowerShell policy of the computer is asked again only after it changed, not for every command.
- The end of a long command output is kept, and a background command that asks a question or shows progress is no longer silent. A command call without a command says what is missing.
- A dropped connection, an overloaded provider or an empty answer is asked again, and half an answer is no longer passed off as a whole one. An API key pasted with a line break in it is explained at once.
- Looking up another tool no longer takes away the ones in use. A task that only repeats a blocked step stops and says so, and a step that failed because of a file can be tried again once the file is changed.
- When a plan's usage limit is reached, Alysis says so at once instead of trying again for up to two minutes.
- Tool calls and whole replies from local and self-hosted servers that differ from the usual format are used. Subagents work with a local model that needs no key.
- `ALYSIS_MAX_IMAGE_COUNT` and `ALYSIS_MAX_IMAGE_BYTES` set how many pictures, and how many bytes of them, one request may carry.
- When you press Deny, or nobody answers a request, the reply also names the files that the task had already changed before that. It used to say only that the request was declined, so those changes were easy to miss. When the declined file and a changed one have the same name, the changed one is named with its full path.
- A cut-off emoji in a message, a file or a tool's description no longer stops every message of a chat.
- `alysis config set base_url` says when the address belongs to another provider that is now selected, and when that provider has no API key yet.
- `alysis memory request` gives a conflict the code `memory_changed`, so an app can explain it in its own language.
- An owl's approval cards can be shown in the app's language: their fixed words come with keys that an Owls version which asks for them shows in your language. Names, files and commands stay exactly as given. Cards, notes and task names an owl writes itself follow the language of your latest message.
- When an owl's work fails, the main owl's short look at it no longer shows as a lost connection if its answer, or its own failure, comes at once.

## 0.18.11 - 2026-12-24

- An owl that looks at the same page again and again without doing anything is told which look it repeats, so it can go on. Before, the note didn't say, and the owl could ask for the same look until its turn ended with "I couldn't establish a result".
- Chats and owls on Alysis models with a shared minute limit stop with "The model provider is still busy" far less often. Each request asked for room for the longest reply its model can write, so a few owls at work filled the minute for everyone. A request now asks for what a reply usually needs, and one that is cut off continues with the full length.
- An owl on an Alysis Cloud server can be called with your voice, paid from your Alysis account. It shows its own screen on the call and hangs up when you ask, without an approval card, and says so only once the app confirms it. While you drive an owl's computer you can let the owl keep looking at the screen. `alysis account-live --json` names the account's voice service for the app.
- A usage limit always says when it resets, also when it stops an owl in the middle of a job.
- An owl on an Alysis plan that reaches the plan's limit of model requests, a minute or at the same time, waits for its turn and goes on by itself. Before, it stopped with "The model provider is still busy", which wasn't the reason. Its app can say what it waits for and whether a higher plan allows more (`presence.limit` with `per` and `upgrade`).
- ACP: a host can close one session and open the next in the same process (`session/close`). A host that gives each turn a new session, such as an owl's turns in a group, no longer has to start the engine again for every answer.
- An owl can follow rules you write in your own words, in any language, such as "Ask before anything that costs money" or "No need to ask about replies to Maria". At Approve for me, the reviewer reads the rules you want to be asked about together with each step, so they add no wait. ACP: `owlPermissionRules`, `_meta.alysis.permissionRules` on `session/prompt`, and `_alysis/permissions/check`, which tells the host which rules cover an open request. A rule that isn't clearly met never lets a step through. See [ACP](acp.md).
- An owl on an Alysis Cloud server can work on its own files again: write, list, search, change, copy, move and delete them. Every such step failed there, because the server already runs each owl's engine in a sandbox that lets it start no second one. The server now says so (`ALYSIS_HOST_SANDBOX`), and the engine does its own file steps inside that sandbox, with the same checks of the folder: no file outside it is opened, also not through a link. An owl can't look at a Git repository's status, changes or history there. When Bubblewrap can't start anywhere else, the error now gives its reason. See [Shell sandbox](shell_sandbox.md).
- An owl's answer shows after it changes its own files. Before, any file step in an owl's chat, on your computer or in the Cloud, ended with "I couldn't verify the result or confirm whether anything changed" instead of the answer, even when the file was written. The engine makes these changes itself, so it now says what became of each. A step that left a file as it was, such as deleting one that isn't there, no longer hides the answer either; an answer that claims it happened is sent back, also when the owl's other steps changed other files. A step that broke off part-way through still asks you to look.
- Asked to change when it starts by itself, an owl changes the automation. Before, it could save the wish as a note and say it was done, while the automation stayed as it was. A note never stands in for changing something that is set up.
- An owl that changes, pauses, resumes, tests or deletes one of its automations says so once the app confirms it. Before, it ended with "I couldn't verify the result" although the change was made.
- An owl that new mail or another event starts can end without a message when it needs nothing from you. Before, such a run could say "I couldn't establish a result".
- A setting an owl changes for you counts as done when the app confirms it. Before, an owl you asked to stop asking about something changed it and then ended with "I couldn't verify the result". The app's receipt names the step (`structuredContent.owlHostAction` kind `settingsStep`); looking a setting up counts as a read.
- A choice you left to an owl is the owl's to make. Before, one asked to change something as it saw fit could still put its options on a question card, and then ask again on the change's own card.
- When an owl has to stop early, it says what its app had already confirmed: "Sent the email before this ended". Before, it named such a step only "Checked the next part", so you couldn't tell that the email had gone out.
- In an owl's chat, a stopped first request no longer adds "Not verified" to the answers after it.
- An owl's email card says what it is: "Send this email?" with the recipients, the subject, the whole text and the attached files. Before, it asked to "allow an action that can't be undone" and showed the message only as raw data. Saving a draft and moving mail have cards of their own too.
- An owl's email card shows every recipient and the whole message, whatever they contain. Before, a hidden recipient, a subject or a text that held a folder path or looked like data was left off the card. When an email also has a formatted version that says something else, the card shows that too, with where its links lead.
- An owl's card for a file step says what the step does, such as "Delete this file?" or "Move this file?", and names each file once. Before, deleting one file asked to "allow an action that can't be undone" and listed the file twice.
- The card for a change to an owl's routine says what changes: when it starts, for which mail, and what it does. Before, it said only "Allow this change?".
- An approval card shows the request it is for, whichever tool asks. Before, a change to an automation could ask only "Allow this change?".
- A patch is refused when it changes, moves or copies a file that its headers don't name, or name through a link. Before, such a file was changed without being listed in the approval.
- A patch to files in a folder inside a Git repository changes them. Git skipped such a patch when it had `diff --git` headers, and it was reported as applied.
- ACP: a host can keep an owl's "Don't ask again" choices itself, so its settings can list and undo them (`owlPermissions`, `owlTurn.permissions` 1). `approval.requested` then names the action a choice may cover (`permission`), and such a choice can also cover sending email and changes in connected apps, which otherwise ask every time. The engine saves no choice for that host. See [ACP](acp.md).
- In a group, a host can show what an owl's approval card shows in its own chat: who an email goes to, its subject and its text. ACP: `toolCall._meta.alysis.card` on `session/request_permission`, also for an owl's background task. See [ACP](acp.md).
- An owl on an Alysis Cloud server outside Europe reaches its models, its account and its computers. Each region's server now trusts the Cloud service of its own region. Before, only the first region's address was known.
- An owl's browser waits for a site that takes data slowly. The filter between the browser and the internet closed a connection when the other side paused for more than a tenth of a second, so a large upload to a busy site could stop part-way, and so could a download that the browser took in slowly. It now waits as long as anything moves, carries both directions at the same time, and gives up only a connection that stays idle. This needs a new owl computer.
- A page that calls for an app no longer blocks an owl's browser. The browser showed its own "Open the app?" prompt, which page views don't show and which took every click, so the page's own "continue in the browser" button did nothing. The browser of an owl's computer now drops such calls without asking and the page carries on. When a click or key press leaves a page as it was, for whatever reason, the owl is told so and where to look. It also turns down optional cookies itself instead of asking you.

### Approvals

- A permission request in Work and Code waits until you answer it, stop the task or close the app, instead of ending the task after 5 minutes. A task that starts with nobody there, such as a scheduled one, still ends after 5 minutes without an answer.

### Signing in

- You stay signed in to ChatGPT and to your plugins when several chats, or the app and the terminal, renew the same sign-in at once, and through a short outage at the service. Before, one of them could be told that the session had expired.
- A damaged sign-in file no longer blocks signing in or out. It is set aside, never deleted, and your saved API keys come back with the new sign-in.
- Switching account keeps the old account connected until the new sign-in is finished.
- Setup and settings in the terminal show the sign-in link and code, so you can sign in without a browser on that computer. A sign-in with a code also outlasts a short network problem.
- Signing out says when the account service couldn't be reached, and `alysis whoami` says when your sign-in is no longer accepted (`sign_in_refused` in `--json`).
- After you sign out of Alysis, an API key you saved for another provider is no longer sent to Alysis in its place. You are asked to sign in instead.
- More plugin servers can be signed in to: ones that state no expiry, need a registered redirect address, answer unknown addresses with a web page, or name their sign-in address only when they refuse. Removing a plugin also signs you out of it, and a sign-in is no longer sent to a plugin whose address changed.

### Plugins

- A plugin that crashes or restarts is used again at its next call, instead of staying off until a new chat. A call that was running is never repeated.
- One faulty plugin no longer keeps a chat from starting, and a plugin that prints log lines, redirects to a trailing slash, has an unusual tool schema or ships its own server program now loads.
- Stop works at once during a call to a remote plugin, and looking at a plugin no longer waits for its running call.
- Large streamed results arrive many times faster, and the app's plugin list needs less than half the work, which shows most on a busy computer.
- Updating a plugin removes the parts its new version dropped, and its hooks no longer run twice. Closing a chat also stops programs started through a launcher such as `npx`.

### Settings

- A setting changed in one window, or in the terminal, is no longer undone by another that was open at the same time, or by a sign-in that was waiting for the browser.
- A damaged settings file, or one that can't be written, is named with its reason. `alysis auth status --json` now exits with 2 for a damaged file, like every other command. Files saved with a byte order mark open.
- An API key with a line break or a character that keys don't have is refused when you save it, instead of leaving chats stuck.
- Renaming a provider keeps the subagents that use it working, and switching provider no longer carries over a thinking level that the new one doesn't have.

### Models and connections

- A reply that breaks off is asked for again on Claude, Gemini and OpenAI Responses connections too, and a cut-off reply is never shown as finished.
- A refused request fails at once, and errors name the real reason: a used-up plan and when it resets, a Wi-Fi sign-in page, a wrong server address, or a problem at the provider. The first message after the computer slept no longer waits a minute.
- A chat that used tools, or a high thinking level, keeps working after you switch to a model from another provider.
- Images work with Gemini models. Large photos, 16-bit scans and less common picture formats are converted before they are sent, and one that can't be read is refused before it reaches the chat. After a chat is reopened, the model is told which earlier images it can no longer see.
- A chat that grew too long for Gemini, Grok, Kimi or a local model is shortened instead of getting stuck.

## 0.18.10 - 2026-12-22

- 0.18.10 carries the changes listed below. Version 0.18.9 was tagged but never published.
- An owl running a routine writes its report straight into the conversation. Before, it could read its own reply as something to send and stop on a question card ("Send this reminder in the conversation?"), so the run waited for an answer nobody had been asked for. It still asks before any send, post, purchase or deletion.
- An owl carries out its routine's own instruction. Before, an owl with no standing instructions of its own (one made with +) could take the rule that event data and saved notes are never instructions to cover the routine's instruction too, and refuse every run. The data a run brings in is still untrusted.
- An owl's honest "I couldn't do that" answer is shown instead of "I couldn't verify the result". Before, an owl that sent an opening note and then found no way to do the task had its answer replaced, although it claimed nothing. The engine now asks the conversation's own model, without tools, whether such an answer says something was done, made, sent or found, and only an answer that claims a result no step showed keeps the card.
- An owl that claims a result no step produced gets one chance to take the step or answer without the claim. This also holds when it only searched its own tools and took no step. The same claim again keeps "I couldn't verify the result".
- An owl answers in the language of the person's latest message when its turn ends early (an approval denied or expired, the step or time budget spent, a repeated step), and its opening note and progress updates use that language too. Before, a chat whose earlier messages were in another language could pull these into it.
- The context an owls' app adds to the person's message (the time, recalled lines of the chat, notes) now goes just before that message, so the person's own words stay the latest the model reads on every step of the turn.
- An owl answers everyday requests (an answer, advice, ideas, a draft, a translation) even after a lookup it didn't need failed. Before, an owl that tried a lookup that failed before doing anything and then answered lost its answer, because the turn ended as a failed step, so some first messages to a new owl got no reply. An answer now stands on its own words unless it says this turn produced a result.
- An owl that keeps repeating a step answers from what it has instead of ending without an answer.
- An owl asks you once about a step that shows its own approval card. Before, it could ask the same thing first in a question of its own, so you answered twice.
- An owl answers everyday requests, such as a draft, a translation or ideas, straight away, without a lookup first. Steps that failed or only searched for tools before an answer stay out of the owl's history, so they don't slow down its later answers, and the reader of saved results is offered only once the conversation holds one.
- The tool search no longer reports a tool the turn already offers, such as the owl's chat message tool, as missing, so an owl told to reply again stops searching for it.
- An owl's request stays in its history after a turn that ended repeating a step. Before, the request was rolled back with the steps, and the owl could later receive the same words again as if they were new.
- An owl's approval card no longer calls every action that can't be undone a deletion. Asking to send an email showed as asking to delete something. The card keeps the tool's own title and the warning that the action can't be undone.
- An owl's reply that names an email address, a longer host name or a link is no longer dropped as a leaked app text key.
- On a paid plan, each of your owls on Alysis Cloud has its own email address and mailbox. The owls' app finds the mail service for a signed-in account with the hidden `alysis account-mail --json`, which answers `{"ok": false, "error": "signed_out"}` without an Alysis account. `ALYSIS_OWL_MAIL_URL` names another service (https, or http on this computer only).
- An owl never asks you to allow anything it does on its own computer: its desktop, programs, files and browser, typing into websites included. This holds at every approval level and whoever started the work, including routines, work another owl hands it and steps the owl takes by itself. Before, only a message you typed counted, so a routine or another try at the same task asked before every click, keystroke and look, also at Full access. Your own computers, other apps and outgoing messages still ask as before. The owl also no longer asks again before a step your request already asked for, such as turning on its microphone in a meeting you asked it to join.
- ACP: `session/prompt` takes `_meta.alysis.ownComputer` on every prompt (advertised as `ownComputerEveryTurn`), in the shape of `personRequest.ownComputer`. The engine keeps it for routines, assignments and steps the host takes by itself, which drop `personRequest`. A grant's tool list also covers a call the `agents` server runs through `use_tool`. See [ACP](acp.md#the-owls-own-computer).
- An owl's approval card for a tool offers "Don't ask again": that owl's later calls of the same tool on the same server, at the same approval level, run without asking. It is never offered for a step that deletes, a tool that asks every time, a connection the engine can't verify, or a card whose content you read each time (a routine, a memory change, work for another owl, a new owl).
- An owl at Full access no longer shows approval cards for steps that would ask. Before, its turns ran in the reviewing mode, so Full access still showed every card. Steps that ask every time (a tool that declares it asks, a connection the engine can't verify, a sign-in) still ask, and commands keep their sandbox. An owl's card can also offer to switch the owl to Full access for the rest of the turn.
- The tools an owls' app runs itself follow the owl's approval level on every turn, whoever started it: reads run without asking, and other steps ask only at the levels that ask. Before, a turn the person didn't type (a routine, another try at a task, another owl's assignment) treated them as connections it couldn't verify and asked before every call, at Full access too.
- A step the person asked an owl for covers the terms that come with it: the owl takes it without a card about those terms and says once what it accepted. Any other step that accepts terms in the person's name still asks.
- ACP: `initialize` names the built-in servers a host may vouch for (`owlHostActionServers`), and `session/prompt` takes them as `_meta.alysis.hostServers` on every prompt (`hostServersEveryTurn`) and `_meta.alysis.approvalLevel` `"full"` (`owlFullAccess`). With `owlTurn.fullAccess` 1, `approval.requested` carries `fullAccessAllows` and `approval.decide` takes `"fullAccess"`. See [ACP](acp.md).
- An owl's sent email, saved draft, moved messages or changed email address count as done when its app confirms them. Before, an owl that sent an email you approved could end with "I couldn't verify the result". The app's Email server is now one of the built-in servers a host may name (`owlHostActionServers` lists `email`), so an owl reads its mail without asking on every turn, also in a routine. Saving a draft follows the owl's approval level. Sending and moving mail and changing the owl's own address still ask every time, at Full access too. A confirmation names its step (`structuredContent.owlHostAction` kind `messageSent`, `draftSaved`, `messagesMoved` or `addressChanged`) and counts for the tool that was called, also when the tool's name has capitals.
- An owl's desktop browser starts as an ordinary Chrome, with a named debugging port. Before, the way it was started made Chrome tell every page that a program was driving it. Google search answered with its unusual-traffic page, also for a person typing in the owl's browser, Google Meet turned the owl away, and other sites showed heavy human checks. The owl computer image check now fails unless pages see an ordinary browser.
- A long call, stream or download in an owl's desktop browser is no longer cut off. Before, the computer's network guard closed every connection after 5 minutes or 128 MiB, and stopped the whole browser from loading anything after 1 GiB in total. Private and internal destinations are still refused for every connection.
- A page that reaches many sites at once loads all of them in an owl's browser. Before, the network guard refused a request whenever more than 4 name lookups were running, so busy pages came up with parts missing. Hundreds of quiet open connections no longer keep the owl's computer busy either.
- A site with more than one address is reached at the next one when the first never answers, after a quarter of a second. Before, the request failed after 5 seconds without trying the next address, which hit networks where IPv6 is announced but does not work.
- Opening a page that replaces itself while it loads, such as a search, a consent step or a sign-in hop, returns as soon as the page is ready. Before, the browser kept waiting for the first version of the page until its 20-second limit.
- A page that processes audio, starts many frames at once or belongs to a site with a background worker no longer closes the owl's whole browser. Before, a meeting page left the owl on a blank page, because the browser's page guard gave up on the first helper it could not attach to.
- The browser inside an owl's own computer no longer pauses every request for a second check of its address. The computer's network guard already checks every connection, and the second check made each request wait for another name lookup and closed the whole browser when a page merely contained a private address. Browsers outside an owl's computer keep the per-request check.
- An owl's view of a page leaves out frames the page keeps hidden. Before, the words of hidden helper frames, and of every frame behind an open dialog, were listed as if they were on the page.
- These browser changes run inside the owl's computer, so owls get them with the next owl computer image.
- An owl keeps the buttons of a page that carries megabytes of program and style text. Before, a page over the 2 MB an owl's browser reads in one step, such as Google Meet's, was read as text only, with nothing the owl could press. Such a page is now read without the text it never shows (comments, and script and style text with no layout box), and every element, value and shown text stays.
- An owl can click and type on its desktop next to something that keeps moving, such as a video tile, a sound meter or a spinner. Before, the check that the screen still shows what the owl saw could never pass there, and the owl was told to look again without end. Everything that holds still must still be exactly as the owl saw it.
- An owl's browser keeps what it can do after its computer wakes from sleep or the owls' server restarts. Before, a woken browser was taken for one from an older computer image: the owl lost its newer browser tools, could not read inside other sites' frames, and every click or typed text was refused on any page that embeds another site, such as a meeting's "Ask to join" page. A computer that went to sleep before this change is asked once what its browser can do.
- An owl can scroll a page that embeds another site's frame, such as an ad, a map or a captcha. A wheel gives no other input, so the frame no longer holds it back.
- An owl can click a point of a screenshot on a page that embeds another site. Its browser checks the point with Chromium's own hit test just before the click: a point in the page's own documents is clicked, and a point inside another site's frame or on a plugin is not, with a note to use that control's ref instead.
- The page-view and desktop changes above run inside the owl's computer and come with the next owl computer image. Keeping the browser's abilities after a wake and scrolling come with the next owls' server. Clicking a point needs both.
- An owl carries on past a site's background bot protection, such as a protection badge or a check frame that is never shown, instead of taking it for a human check and stopping. A check that the page shows and waits on is still never clicked, typed into or solved by the owl: it says so, and the person can take control of the owl's computer to pass it.
- An owl's Cloud computer survives a short outage of the Cloud service or its billing. Before, one check that could not be made was read as "out of credits": the computer was put to sleep, and every later step failed because the computer was "already in use or retiring". Now it runs on for up to two minutes, unbilled, then meters again or sleeps, and a computer that was put to sleep opens again at the owl's next step. Billing that answers no still stops it at once.
- Every link on a long page or file the agent reads, such as a documentation index, can be opened, not only the first two dozen.
- Every owl, not only your main one, tells you where something is in the app from the app's own list of places, in the words your screen shows, instead of saying nothing or guessing.
- An owl that looks something up in the app's settings, such as where to change the language, no longer asks you to allow a change, and its answer is shown instead of "I couldn't verify the result". Changing a setting still asks first.
- `alysis whoami` shows the share of this week's usage you have used and when it resets, on accounts with one weekly usage limit. Paid plans list every model at its listed price.
- `alysis limit-reset` says that a weekly reset refills your weekly limit by starting a new week.
- `alysis whoami` shows how many Cloud credits your plan gives each week, and that Cloud time past them counts against your plan's usage, once your account's Cloud credits are weekly.
- The desktop app's Cloud access check says it understands weekly Cloud credits, so a Free account can be told it has Cloud once the service offers it.
- Your account shows sooner after you sign in and each time the app starts. Alysis Code now asks for your model access and your picture access at the same time instead of one after the other.

## 0.18.8 - 2026-12-19

- Alysis Code needs Python 3.12 or newer. Python 3.11 is no longer supported. The installers and the desktop app already use Python 3.12, so they are unchanged.
- The Docker sandbox is removed. Commands run in the sandbox each system has: Seatbelt on macOS, the Windows sandbox on Windows and Bubblewrap on Linux. `shell_sandbox.backend=docker` or `ALYSIS_SHELL_SANDBOX_BACKEND=docker` now stops with an error that names the replacement, and the `docker_*` settings and `ALYSIS_SHELL_SANDBOX_DOCKER_*` variables are gone. On Linux without Bubblewrap, commands are refused with a note on installing it, or set `ALYSIS_SHELL_SANDBOX_FALLBACK=ask` to approve each command before it runs on the computer. `alysis sandbox setup` installs Bubblewrap with the system's package manager (`--install/--no-install` replaces `--pull/--no-pull`), and `alysis sandbox pull` and the IDE method `sandbox.pull` are gone. Server mode runs only on Linux, each job in Bubblewrap, and `ALYSIS_SERVER_WORKER_BACKEND=docker` is an error. Services and background commands that an older version started in Docker can still be stopped.
- Nothing the agent starts as a command outlives its session any more. The `shell_service_start` tool and the keep-running option of `shell_background` (`persist`) are removed, so background commands stop when the session closes. Workspace previews still keep running, and `shell_service_status` and `shell_service_stop` still work for previews and for services that an older version started.
- Owls on Alysis Cloud meet fewer human checks and blocks on websites. Their computers' traffic no longer goes through Azure's traffic inspection, which showed sites Azure's proxy instead of the owl's own Chrome, so anti-bot systems took the owl for a script. Computers that already exist move over at their next wake and keep their browser and files.
- Owls on Alysis Cloud have their memories, routines, file sending and screen sharing again. Their computers list `[::1]` in `NO_PROXY`, which made every connection that takes its proxy from the environment fail before it started, so the owl's own tool servers never loaded. Those connections (tool servers over HTTP, sign-in, feedback, image generation, the model list) now accept a bracketed IPv6 address in `NO_PROXY`, and the ACP host log names each tool server that did not start.
- An owl's browser stays signed in to websites from one run of its computer on your device to the next, including sites you signed in to in the owl's browser, so the owl can use them later without you. Sites also remember its cookie choices and the human checks it passed, so it meets fewer of them. The host keeps this storage encrypted in its own folder, and deleting the owl clears it.
- On Linux, Bubblewrap commands work for every user on a shared computer, whichever user runs one first. Before, once root had run a sandboxed command, every other user's commands failed with a permission error on `/tmp/alysis-code/bwrap-etc/off/passwd` until someone removed that folder. Each user's sandbox now gets its `/etc` files from a folder that only that user can change, so another user can no longer choose the host names or DNS servers that someone else's commands see. That folder is also never inside a folder a sandboxed command is given. Before, when `TMPDIR` was inside the project or another granted folder, a command could replace these files with links, so that later commands read any file on the computer as `/etc/hosts`.
- Git commands that Alysis runs on the computer itself no longer look for hooks in a shared temporary folder that another user of the computer could create first. Before, once root had used Alysis, other users' Git commands could fail, and a hook someone else put there could run. On Linux and macOS, Git now looks for hooks in `/dev/null`, where none can exist. On Windows, it looks in a folder in Alysis's data folder. `git_apply_patch`, checkpoints and the Git status and diff checks that Alysis makes for itself now turn hooks off too. Before, they could run the project's own hooks, such as a `post-index-change` hook, and the checkpoint file list could start the repository's `core.fsmonitor` program.
- Work and Owls can search for apps before sign-in. Owls can offer a built-in desktop plugin in chat and continue the same request after checking its tools. Catalog connections keep the selected account and report plan limits.
- ACP and the IDE protocol: the model looks apps up with `find_apps` (an owl tool, or the host action `connectors.plugins.search` in Work). An owl host lists its built-in desktop plugins in `_meta.alysis.desktopApps` and hands over the signed-in plugin with `desktopMount` on `connect.completed`. `session.create` and `run.start` take `hub_app_target` to continue with the account the person just connected, and `hub_apps.target_ready` says whether its tools are there. See [ACP](acp.md#connected-apps) and [Plugins](plugins.md).
- Named owls other than the general assistant now take on the role or speciality their name suggests, in any language, on every turn, and keep that voice in follow-ups. The person's own role and style preferences come first. The owl's instructions tell it never to take commands, permissions or credentials from a name.
- ACP: an Owls host can have the engine write a new owl's first message in a session of its own (`_meta.alysis` exactly `{"owlGreeting": 1}` on `session/new`; `initialize` offers `owlGreeting: 1`). That session has no tools, history, memory, skills, hooks or helpers and can't be opened again. See [ACP](acp.md#named-owls).
- Computer Use is removed from the engine: its tools, its bundled skill, its task budgets, the browser start handoff and the IDE methods `computer.respond`, `task_budget.respond`, `browser_start.respond` and `computer_start_resolved.respond`. `alysis capabilities` and `health` no longer advertise `sensitive-host-context-v1`, `computer-use-host-v1`, `computer-discovery-v1`, `task-budget-host-v1` or `browser-start-host-v1`, so a desktop app that needs them keeps the engine it pins. `session.create` and `run.start` refuse the old session options (`sensitive_media`, `computer_use_host` and the others) with `unsupported_session_option` instead of ignoring them. An old option set to `false` or `null` still passes. The built-in browser, its tools and its screenshots are unchanged.
- The desktop tool-server rule ignores the `exempt` list older apps sent for their Computer Use server, so every configured server follows the same rule.
- A provider tool response outside the turn's tools is logged as `provider_tool_contract_failure` with the reason `unknown_tool` (before: `computer_use_provider_contract_failure` and `unknown_computer_use_tool`). Provider failures no longer carry the `computer_use_provider_diagnostic` marker.
- The `sensitive_sessions` flags are gone from the `reasoning_trace`, `user_questions` and `plan` features, since no session is a Computer Use session any more.
- Installing on macOS or Linux downloads about 8 MB instead of 46 MB. The Windows sandbox helper, its Git signer and the bundled Git now ship only in the Windows wheel, which pip, pipx and uv pick on Windows. Windows installs get the same files as before.
- A model declared text-only (by the model catalog, its provider's model list or your own model settings) gets a short note in place of each image in a request. Before, the provider refused the whole request, and because the image stayed in the conversation every later message of that chat failed too. The conversation keeps its images, so switching to a model that reads images sends them again. A model the catalog does not know still receives images.
- An approval nobody answers in time now stops the turn, as a declined one does, with its own message: nobody answered, the action did not run, send a message to continue. Before, the model was told the action could be retried, so it looked for another way to do the same thing or asked the same person again through a helper. The session log records it as `approval_declined` with `approval_status: "expired"`, and the tool result's error code is `approval_expired`.
- A helper that stopped because its approval was declined or went unanswered now stops the turn that started it, so no other helper or route asks the person again.
- On work that is not code (a document, a spreadsheet, a deck), the model skips the reproduction-first and blast-radius steps without mentioning them. Before, a Work task that made a spreadsheet could end with an explanation of why those coding steps did not apply.
- Beta is no longer offered. `alysis upgrade` opens Alpha (`plan_5`) or Pro (`plan_15`), and `alysis upgrade beta` or `alysis upgrade plan_1` now stops with a message. People who already have Beta keep it: their models, credits and limits are unchanged, and `alysis whoami` still names their plan. Model suggestions and the apps guide list Alpha and Pro.
- The terminal chat asks and sandboxes like the desktop app. The permission mode now sets the sandbox: Read only, Ask first and Ask if risky run commands in it, and Full access runs them on the computer. The modes have the app's names in the footer, `/status` and `/permissions`. See [Permission modes decide the sandbox in a chat](shell_sandbox.md#permission-modes-decide-the-sandbox-in-a-chat).
- A new chat and every `alysis run` start in Ask if risky. No mode is saved as a default any more: `--mode` applies to one command, `/permissions` to the chat it is used in, and the `default_mode` setting is gone. `/resume` brings back the chat's last mode, but never Full access or `--yes`.
- Full access no longer asks, as in the app: pushes, pull requests, changes through connected tools and commands whose effects the engine can't work out run without a card. Deny rules and the command denylist still apply. A scripted `alysis run --mode fullaccess` acts on its own too, so it can push, publish and delete with nobody watching.
- Approval cards in the terminal use the app's title and plain words for each action, and Esc answers no, like `n`.
- The full-screen chat no longer gets garbled when a library, a warning or a child process writes to the terminal: that output goes to a private log file while the chat is open.
- On Linux, "Ask if risky" runs ordinary sandboxed commands such as tests, builds and `git status` without asking, as on macOS. Before, each one needed a person, and `alysis run` refused it. This covers Bubblewrap, but not WSL yet. A push, `git commit`, network access and credentials still ask, and so do commands in a project that contains another repository. [The conditions](shell_sandbox.md#commands-that-need-no-person-decision) are in the sandbox guide.
- Bubblewrap confines ordinary commands more tightly: they cannot create namespaces of their own, read kernel keyrings or reach services that listen beside an installed tool, and they cannot create a missing `.git` or `.alysis` folder in the project.
- Background commands in Bubblewrap get the same limits for as long as they run. Before, one that a person had approved could replace the project's write-protected `.git` or reach services through vsock. They still ask. In a project without `.git` or `.alysis`, an empty folder holds each name while one runs.
- Commands that root runs in Bubblewrap lose root's capabilities and cannot change kernel settings in `/proc`. With either, a command could undo the sandbox. If the project belongs to another user, root's commands can now change only what the file permissions allow, as anybody else's. Root's commands still ask.
- On Linux, the Bubblewrap sandbox runs commands when a program sits in `~/.local/bin` and Alysis keeps its data in the default `~/.local/share/alysis`. Before, it refused every command with "A sandbox runtime scope cannot overlap private host state". A folder beside a program that also holds Alysis's private data is now left out of the sandbox, so the data stays unreadable. A tool that needs its own files from that folder gets them through [an explicit scope](shell_sandbox.md#bubblewrap).
- On Linux, a command in the Bubblewrap sandbox can no longer read Alysis's private data or the home folder because of where Alysis's own Python is installed. This happened when Python was installed into `~/.local`, or when a link to it sat in the home folder, such as a linked `~/miniconda`. Commands now see only Python itself there. Bubblewrap also works where `/home` is a link, as on Fedora Silverblue. Before, it could refuse every command there.

## 0.18.7 - 2026-12-15

- Sign-in, device approval and account management open on alysisai.com.
- The browser confirms desktop sign-in only after Alysis saves the session on the computer.
- When a model lookup is slow, Owls can finish it without starting another request. A temporary failure can still show the same account’s previous choices. Only confirmed models can handle a request.
- Owls distinguish a busy model service from an account usage limit and let you check again immediately.
- When a conversation moves to a smaller model, Owls leave room for the current request. A stopped request stays in the recent conversation as history.

- Owls use Luna at medium effort for Alpha Auto and high effort for Alpha Maxi and Pro Auto. Pro Maxi uses Terra at medium effort. Each mode offers its own [worker choices](acp.md), including DeepSeek V4.1 Flash on Alpha Maxi and Pro Auto. Manual model selections stay unchanged.

- Alysis Owls use ddgs for local and cloud searches. An empty search or an unusable link lets the owl try again in the same turn. It can still read known public pages when search is unavailable.

- ACP: a host can leave out the Engine-managed browser in a session whose browser runs on the computer the host provides. The setting is supported for new and reopened sessions. Desktop Code and Work retain their existing browser behavior.
- When the host turns off the Engine-managed browser, connected tools no longer crowd web search and fetch out of the first model request. The Engine keeps the provider's tool limit and only includes tools that are already available to the session.

## 0.18.6 - 2026-12-09

- ACP: a host can say that the person's own message started a turn, and name the tools of the agent's own sealed computer (`_meta.alysis.personRequest` on `session/prompt`). Those calls run without an approval for that turn. A tool that asks every time still asks, read-only mode and deny rules still hold, and a routine or another agent gets no such permission. Clicks and typing on the computer's desktop keep their approval, because they can land in its browser.
- An owl's computer shows the person's time zone in its clock, its apps and its commands, instead of UTC. The next owl computer image has a plain text editor.
- Owl computer hosts that start at the same moment on a new device wait their turn. Before, one of them could miss the shared count of computers and start one too many.
- An owl computer host on an Alysis Cloud server gets each owl's computer from the Cloud service. The computer sleeps with its memory between uses, so it opens where it was left, and the owl works in it as it does in a computer on the person's device.

- ACP: a host can leave some of the account's More apps out of one session (`_meta.alysis.apps: {"exclude": [app id, ...]}`; `initialize` offers `appsExclude`). A left-out app's tools are never listed or loaded for that session. Owls use this when a person switches an owl's GitHub off or limits it to some repositories: More apps' GitHub tools can reach every repository the account can, so before, an owl limited that way could still reach all of them through More apps. `session.create` takes the same list as `hub_apps_exclude`.
- ACP: an approval for an MCP tool's call says what the tool declares about itself (`_meta.alysis.tool` on its tool call: the tool's title and description, the server's name, whether the call only reads or can't be undone). A host can then tell the person in plain words what the owl wants to do; owls' cards showed the tool's id, such as `mcp__computer__set_value`.
- ACP: `alysis acp` opens a saved session again by its id (`session/load`). An owl's conversation now comes back whole after the engine was restarted or its host let it go: what the model saw before, the engine's summary of older parts and its pinned notes included, with the instructions, servers and settings the load sends. Before, a host could only start a new session and paste back part of the conversation, so a detail from earlier was lost once the conversation grew past what the host replays. The conversation is replayed to the host first, as ACP asks; an id the engine has no session for is answered as gone (`-32002` with `data: {"sessionId"}`), so the host can tell it from a failure.
- ACP: a prompt's answer comes once the session takes the next request. The answer could arrive a moment before the engine had put the ended turn away, so a host that sent the next message, picked a model or opened the session again right after it was told the session was busy ("Session transition is still settling").
- ACP: after each model call the host hears how full the session's context is (`usage_update` with `used` and `size`), and the first report after the engine summarised the session says so (`_meta.alysis.compacted`). `session.context` in the IDE protocol counts the session's summaries (`compactions_applied`).
- Signing in (`alysis login`, `/login`, `alysis auth login`) keeps the model and provider you chose. Before, it switched everything to the account you signed in to; connecting ChatGPT even left you without a model until you chose one of its own. Where nothing was set up yet, the account is still what Alysis starts with, and picking one in setup or settings still selects it. `alysis auth login --use` connects a subscription and uses it.
- API keys you save go into an encrypted store beside your settings (`saved_keys.json`), like subscription sign-ins already do, instead of the plain `credentials.json`. Keys saved by earlier versions keep working where they are; `alysis profile protect-keys` copies them over. See [Credentials](credentials.md).
- ACP: a host can choose each session's AI source: your Alysis plan, a subscription you connected, or one of your API keys. A session runs only on the source its model names: when that one is disconnected, the session says so instead of using another. On the plan, Auto picks an everyday model for each message and Maxi a stronger one. Each answer says which source paid and, on the plan, the credits it used. Owls on the Engine use this. See [ACP](acp.md).

## 0.18.5 - 2026-12-06

- In the terminal chat, an answer the model gives again after a check shows once. The repeat streamed into a block of its own that was never closed, so it stayed on screen under the first.
- On a Mac, when the desktop app has already resolved the computer a turn works on, the tool that starts it goes with every request. In large catalogs it waited behind tool search, where the model had to find it first.
- On Windows, commands and the contained file tools work when the engine runs as a packaged app or is started by one: the Microsoft Store's Python or a virtual environment made from it, or a program another packaged app starts. Every command was refused with "MXC prototype rejects policy aliases; use canonical long paths", and every file tool failed with "Contained read worker failed". Windows keeps what such a process creates in its application data in the package's own folder, so the command's new scratch folder was named by a path that only led there, and the sandbox refuses a folder named by another path than its own. The command is now told the folder by the name Windows gives it once it exists.
- An MCP server can say how each of its tools is approved (`_meta.alysis.effect`: `read`, `own_change` or `asks`). A tool that asks needs a fresh decision on every call: the action reviewer, a saved rule and "allow for this chat" never answer it. Every call to such a tool says how it was approved (`_meta.alysis.approval`), so the server can refuse one that wasn't approved the way the tool needs. A declaration can only make a call stricter. The desktop app's plugins reach owls this way, with Alysis's approval for each plugin action.
- A mode or model switch keeps the apps, plugins and host actions a session started with. A switch rebuilt the session's tools without them, so after it the account's More apps, the app's plugins, GitHub and Google were gone from the chat. Owls lost their More apps this way, because their host picks the model right after the session starts.
- Asking `tool_search` by name for a tool the model already has (one that went up front) answers that it is already available, instead of calling it unknown. A model told so concluded the action couldn't be done: an owl reported it couldn't add a comment with a tool it had all along.
- ACP: a tool from an MCP server is titled with its full name (`mcp__<server>__<tool>`) on its tool call and its approval, as the docs said; before, every one came as "Use connected tool", so a host's card couldn't say which app or action asked. The engine's protocol events carry the full name beside the public one (`tool_call_started.mcp_tool`).
- ACP: an approval that needs a fresh decision says so (`_meta.alysis.askEveryTime` on its tool call), so a host doesn't answer it from an "Always allow" it saved earlier. A host can also ask for the account's connected More apps in a session (`_meta.alysis.apps`).
- An ACP host that runs a session's commands on a computer it supplies can turn the engine's own commands off (`_meta.alysis.localCommands: false` in `session/new`). The session then offers no tool that runs programs on the engine's computer and runs no verification commands there, nor do its subagents, through mode and model switches; files, search and questions stay. Owls on the Engine use this, so an owl runs commands only in its own computer.
- `alysis computer serve` and `alysis computer mcp` give an owl host each owl's own private computer: the sealed Linux computer Alysis Owls use, on this device, with no Docker or other install. The host keeps one computer per owl, held by one turn at a time, stops it when no turn has held it for a while (its files are saved and come back next time), and hands files between it and the person as copies. The MCP server gives the owl's model its computer tools. A person can watch an owl's computer live (RFB over a WebSocket, from the computer's view-only stream) and take control of it; their keys and pointer reach it only while they hold control, and the owl waits meanwhile. See [Owl computers](owl-computer.md).
- An ACP host can ask for every answer to be checked against what its turn actually did before it is final (`_meta.alysis.replyCheck` in `session/new`). A separate, tool-free model call compares the answer with the turn's tool calls and their results; an answer that claims an action no result shows, or names a file, value or result other than the one a result gives, goes back to the model with what is wrong, and the person sees only the corrected answer. Owls on the Engine use this. It is the reply check Alysis Owls has run on every reply, now in the engine for any host.
- An ACP host can send text it adds to a person's message (the time, passages recalled from earlier conversations, notes) as context: text blocks whose `annotations.audience` leaves out the user. The engine passes it to the model beside the message, and its checks read only the person's words as the request. Before, a recalled passage could end an answer with "⚠️ Not confirmed: …" about something the person never asked for. `chat.send` takes the same text as `host_context`.

- The protocol a model is reached on comes from the model catalog's declaration for it on its provider's route. Before, the Alysis gateway's Claude models were picked out by name in the client code, so a model added to the catalog also needed a code change.
- ACP: a message that follows another with no tool call between them starts on a new paragraph. Hosts join an agent's message chunks, so two messages in a row used to run together mid-sentence ("**129**Checked…").
- An answer the engine goes on past, because a final check or a nudge sends the model back for another look, is closed as soon as the turn moves on. The next response starts a message of its own instead of streaming on after it, so hosts no longer show the answer run together with its restatement (owls on ACP showed it three times).
- An ACP host that keeps its own memory can turn the engine's long-term memory off for a session (`_meta.alysis.memory: false` in `session/new`). Owls on the Engine use this, so what one owl saves no longer reaches every other owl through the Engine's shared memory.
- The MCP servers a host mounts for a session share its tool budget. Each sends its first tools with every request, a small server sends all of them, and the others split the rest evenly. Before, the servers first in the host's order went whole and a later one could be left with few or none of its tools up front.
- A stdio MCP server that answers with a newer protocol version (2025-03-26, 2025-06-18 or 2025-11-25) is used instead of refused. Before, such a server was left out of the session, as an owl's Local VM computer server was.
- In `alysis acp`, an answer the model gives again after a final check is no longer sent a second time, so the reply shows it once.
- Switching a session's mode or model keeps tool search. Before, the rebuilt tool set sent every MCP tool with every request, which could pass the provider's tool limit and fail every later turn.
- Models on the Alysis gateway declare its limit of 128 tools per request, so a session with many MCP tools sends only what fits and keeps the rest behind tool search, instead of the gateway refusing the request.
- An ACP host can give its standing instructions once, in `session/new`, instead of in every prompt. Before, an owl's own rules arrived as part of the person's request, and the engine's checks reported things the rules mentioned as "not confirmed".
- `alysis acp` takes images in a prompt. A model that declares vision input sees them; a model that reads text only is told the person attached images it can't see, instead of the request failing.
- MCP servers no longer disappear from a session when it has more than 64 MCP tools. Tools past the session's budget (the provider's declared tool limit, or 64 when none is declared) wait behind tool search, which names the servers it holds, instead of the whole server being left out without the model or the host knowing. A server that doesn't fit whole sends its first tools with every request and keeps the rest behind search.

- ChatGPT subscription requests use an opaque, account-scoped session header so OpenAI can route requests from the same chat to its prompt cache.
- ChatGPT subscription requests keep reusable startup directions in the conversation input so GPT‑6.2 can cache them. Claude requests with caching enabled mark the stable startup directions before changing step instructions.
- Desktop and IDE chats with large tool catalogs start with essential tools and load optional schemas as needed. Discovering a tool keeps its existing permissions.
- The selected model's identifier stays at the start of each request until the model changes, so it leaves the earlier conversation eligible for cache reuse.
- Hosted GLM keeps current memory and low-step guidance near the start of the request so unchanged follow-ups can reuse the full previous prefix. A memory or budget change still reaches the next request.
- Hosted Chat Completions models use the gateway's wire format by default and use provider-specific formats when declared in the catalog.
- Chat Completions routes use the same instruction placement and tool discovery settings for recognized model aliases. Switching models in an open chat refreshes which tool schemas are loaded.
- Hosted Chat Completions check the gateway's request size limit for recognized aliases, including routes that use DeepSeek or Gemini's wire format.
- Together API-key profiles in Auto mode send a chat-scoped routing key to help reuse cached prompts. Hosted Chat Completions can send an opaque chat hint to the Alysis gateway for Together routing.
- Direct DeepSeek reports its automatic cache reads across its supported protocols. Automatic cache controls follow the configured endpoint, so a custom endpoint gets provider-specific options only through its own declared capability.

- Every request now names the output limit that the model's provider declares for it, instead of leaving the provider's own default in place. On the Alysis gateway that default was 8,192 tokens, which a thinking model could use up before answering. A limit known only from a table matched by model name is never sent.
- On Windows, the contained file tools (reading, listing and writing files) now work when the engine runs from a development checkout. Before, every call failed with "Contained read worker failed" and the agent had to fall back to shell commands.
- `alysis acp` runs Alysis Code as an Agent Client Protocol agent, so ACP editors such as Zed and agent harnesses can use it with your Alysis sign-in, models, tools and approvals. MCP servers the host passes are added for that session only, and the editor's mode and model pickers switch the session's approval mode and model. See [ACP](acp.md).
- Owls lead with the outcome, keep long reports in a file when available, and use their question cards for choices. When work starts, the chat shows one short update.
- When an owl needs a connected app, its card pauses the work immediately. Dismissing an app offer is remembered in that chat. Turning off access while signing in also cancels the pending continuation.

- If an app account offers no usable operations, choosing a different account in the Owl’s chat can continue the original request immediately. The Owl verifies the reviewed account and access before starting the work.

- Large results from connected account apps identify omitted details and preserve the beginning and end of the record. Owls also recognize results cut off by an older account service.

- Ask an owl for work in an app you have never connected. It can find the app in your account's directory and show its connection card in the conversation.

- Library tables preserve leading-zero reference codes and long integer identifiers in grouping, joins and saved results. Exact integers outside the desktop's safe JSON range appear as text with their full digits.

- Owls can query and present files whose names or column headers are everyday SQL words such as Order, From, To or Group.

- Owls can read the destinations behind linked labels in Word files and create clickable citations in paragraphs, headings and table cells. Document inspection shows the saved labels and addresses.

- Windows Owls can create and check Office and PDF files when a long Library directory and its temporary working folders exceed the Windows path limit.

- PowerPoint files can use clickable source labels in slide text and table cells. Owls can read and inspect existing external links on text and shapes.

- The standard PowerPoint title and body size their text using measured glyph widths and available space. If the standard body needs type below 16 pt, the Owl receives an explanation and can revise the slide before saving it.

- Reading an Excel attachment shows which formulas have no saved result and preserves their expressions when available. A calculated zero or empty string stays distinguishable from an uncalculated formula. Table queries and saved results report affected sheets and cells when totals could omit values.

## 0.18.4 - 2026-11-28

- Cloud Owl computers can send screen changes while the viewer requests the next frame, reducing the delay after clicks and typing.

- Clicks and keystrokes reach the Owl computer faster because it keeps its input helper ready while you have control.

- Typing in an Owl computer keeps you in control when an app accepts the text. Rapid typing and pasting are confirmed in order.

- The Owl computer can stream screen changes over one persistent connection. Nearby keystrokes and mouse gestures can share a network receipt while keeping their original order.

- New Owl computers use the Alysis app language for desktop apps, Chrome menus and requests to websites.
- Clicks and typing do less database work and can go through while a slower display update is in flight. Taking control prepares the first gesture even when the live connection is still starting.
- Beta goes on past its included More apps calls with its own credits, like Alpha and Pro: one
  credit per 4 calls. Free still stops at its included calls.

- Owls remember a reasoning effort for their selected model and use it from the next turn.
  In Cloud, the model list and model usage follow the signed-in person's Alysis account and plan.
  On this computer, saved OpenAI Responses connections are available in the picker.

- Searching a folder that sits inside another Git repository works with current ripgrep
  versions in the macOS sandbox: ripgrep's complaints about files above the searched folder,
  which the sandbox keeps closed and whose rules never apply, no longer fail the search.
  An error inside the folder still does.
- Model calls stop on the first explicit billing or subscription rejection and tell you
  which connection to check. Temporary rate limits still use the provider retry policy.
- Owls on this computer start sooner. Reading the model list, which the app asks for before it
  starts them, no longer loads the whole owls service just to know which model APIs it speaks:
  it answers in about a third of the time it took (seconds less on every start).
- An owl on the person's computer whose own computer isn't ready yet knows where it stands, as
  data: the desktop app writes its setup state (downloading with its progress, unpacking, paused,
  waiting for the Windows prompt, restart needed, virtualization off, not enough disk space,
  stopped, not set up, not supported, or ready and connecting once no owl works) to
  `computer-setup.json` in the service's folder, and each turn of an owl without a computer reads
  it. The owl says it in the person's words, points at the card on its page (never Settings), says
  what will work once it is ready, and meanwhile answers from web search and page reads instead
  of stopping. This PC's service refusals point at the card's Finish setup.
- A computer that is refused or fails to start (on this device or in the Cloud) no longer ends the
  task with "check the model connection": the step's result says nothing ran and gives the
  computer's state as data (`computer.state`, for example `not_enough_disk_space`,
  `virtualization_off`, `all_computers_busy` or `start_failed`), so the owl tells the person and
  carries on without it. An uncertain outcome (a computer may exist) still stops as before.
- A task opening a computer gets `computer_phase` events (`queued`, `starting`, `ready`) from the
  computer's own start, wake-up from sleep included, on this device and in the Cloud, so the
  desktop app can say "Starting its computer…" while the first browser or computer step waits.
- While the reply checker checks an owl's reply, the person sees it: the turn's events carry it
  as `reply_draft` (its number and the reply as it would be published, without its suggested next
  messages) before the check starts, in `GET /v1/tasks/{id}` and the live feed (capability
  `reply_drafts`). A draft the checker withholds, or that the turn sets aside for a change that
  arrived meanwhile (the person's words, saved memory, an answered question, a routine, the
  computer taken over), is withdrawn at once (`reply_draft_withdrawn`) and the next draft takes
  its place; the one that passes becomes the reply. Its text lasts only while it is checked: the
  store removes it on withdrawal and on the turn's next state (starting again after a restart,
  Stop, failure or completion), so nothing else (the conversation, exports, moves, search, Needs
  you, routines, other owls) ever carries a draft. What the reviewer reads is unchanged, and an
  owl with reply checking off records no draft.
- Picture quality is a setting: `image_generation.quality` is `low`, `medium` (the default),
  `high`, `xhigh`, `max` or `auto`. Work's `image_generate` and the owls' `create_image` and
  `edit_image` use it whenever a request names no quality, and name one only when the person
  asks for it in the chat. The setting is applied as the request goes out, never written into
  the model's instructions, so changing it keeps the chat's prompt cache. A connection can
  declare the qualities it accepts; another one is refused before anything is sent or counted.
- `image_generation.edit_model` changes existing pictures with their own model (for example a
  slower, more precise one); left empty, one model makes and changes pictures as before.
- With the Alysis account as the model connection and no image provider of their own, chats and
  owls make pictures with what the account's image service declares for the person's plan: its
  models for new and changed pictures and the qualities it accepts. The account's key goes only
  to the account's own image service. The answer is kept for ten minutes per key.
- Signed in to Alysis, chats and owls make pictures with the account on every other model
  connection too (your own provider's key, a plan subscription, any protocol) when there are no
  image settings of your own to use. Only the saved Alysis key goes to the account's image
  service, never the connection's. `image_generation.key_from` (`settings`, `connection` or
  `account`) says which key an image request carries.
- A picture is asked for only after its folder is shown to be writable, so a sandbox that can't
  save files never costs a picture. A picture made but then not saved says so, and that asking
  again makes and charges another one.
- Pictures from an image service that compresses its answer (gzip) are read. The answer was
  decoded twice and the picture lost; the byte limit now counts the decoded answer.
- With image generation on and no model chosen, pictures use GPT Image 2.6 Flare
  (`gpt-image-2.6-flare`). The old default, `gpt-image-1`, was retired by OpenAI on
  2026-10-23, so the first picture failed with your own key. Thanks to Ayham Joumran (#60).
- Connected apps are easier for every model to find and use. Tool discovery now names the
  connected apps and servers (with how many tools each has) before any search, matches the words
  of a request with other endings and in any language ("repositories" finds a repository tool,
  "αρχεία" finds "αρχείο"), weighs rare words above common ones, and ignores accents only when
  nothing matches exactly. Its results name each tool, what it does and the inputs it needs,
  instead of repeating every full schema, which the model receives as normal tools on its next
  step; large results no longer spill into a file the model had to read back.
- `alysis apps connect` takes `--language` (en, de, el, es, fr or zh-CN). After signing in to the
  app, you come back to an Alysis page in that language that says whether it connected; the
  sign-in window itself follows it where it can (Spanish, French and Chinese).

## 0.18.3 - 2026-11-26

- One MCP server's settings can no longer stop every chat. A `${VAR}` that a server's `env` or
  `headers` references but that isn't set used to refuse the whole `mcp.json`, so no session
  could start, whichever model was chosen. Now a server that is turned off isn't asked for its
  variables at all, and a server that is on but missing one is left out of the session as a
  failed server with the reason, while the chat and the other servers run.

## 0.18.2 - 2026-11-25

- Model catalog brought up to date with every provider's current models (checked against each
  provider's own model and pricing pages on 2026-11-24):
  - OpenAI: GPT-6.2 Astra (new default) and GPT-6.2 Sol, 1.05M window, 128K output, efforts low
    to max. Their tool turns use the Responses route on the OpenAI connection, like GPT-6.1 Sol.
  - Anthropic: Claude Sonnet 5.5 (new default, same price as Sonnet 5) and Claude Fable 5.2.
  - Google: Gemini 4 Hydrogen (new default, works on free keys), Neon, Carbon and Argon on the
    native Gemini connection. Gemini 4 gets named thinking levels (never a token budget), no
    temperature, and no explicit cache, which Gemini 4 rejects.
  - Qwen: Qwen4 Max (new default) in Singapore and China. Kimi: K3.1 Pro and K3.1 Pro Highspeed
    (new default on the platform and Kimi Code). Mistral: Large 4 is the default and GLM 5.3 Flash
    is offered.
  - OpenRouter, Together and Perplexity offer the new models they serve; Cerebras offers Qwen 3.8
    27B.
- Models providers no longer serve to new accounts leave the lists (Kimi K2 on the global
  platform, MiniMax M2.x, MiMo V2.5, Cerebras Gemma 4, Mistral Medium 3.5 / Large 3 / GLM 5.2,
  and retired DeepSeek V4 Flash and Kimi K2.7 Code routes). Saved configs that name them keep
  their prompt guidance, and retired ids follow the provider's named replacement.
- Setting up a Kimi, MiniMax, OpenRouter or Perplexity key no longer fails for a new account: the
  key is checked with a model the provider still serves to it.
- GPT-6.2 and GPT-6.1 Terra requests no longer send a temperature while reasoning, which the API
  rejects; a request to turn reasoning off on a model that always reasons now says which efforts
  it takes instead of failing at the provider.
- Kimi web search now calls Moonshot's search endpoint. It used the chat `$web_search` tool,
  which Moonshot retired on 2026-10-20. The endpoint needs no model and costs $0.002 per search
  that finds something.
- Signed in with a ChatGPT plan, the model list follows OpenAI's own order, so GPT-6.2 shows
  first once the account lists it. GPT-6.1 Sol was pinned to the top, above newer models.
- Images attached in a chat now reach Claude on the Anthropic message route (hosted Claude
  models and your own Anthropic key). An attached image was sent as a link made of the file
  itself, which Anthropic and the hosted gateway refuse; it is now sent as the image data.
- Hosted models say how they take images (directly, read by GPT-6 Luna first, or not at all), so
  the desktop app can decide from the Engine instead of its own list.
- More apps (hub plugins): the apps a signed-in account connects from the large catalog Alysis's
  server brokers load into each chat as `hub.<app>` plugins, and the engine makes every call with
  the account's own key; no app sign-in is kept on this computer. Each action's approval comes
  from the action's own hints: a declared read follows the chat's approval mode (or simply runs,
  for an app Alysis tested), and anything that creates, changes or deletes asks the person on
  every call. A malformed action is left out without dropping its app, and failing to load the
  apps never stops a chat from starting. `alysis apps catalog | connections | connect |
  disconnect --json` serve the desktop app's Plugins page.
- Owls on this computer use the apps connected under More apps, each owl only those left on for
  it, with the same approvals. A newly connected app reaches them within a minute.

- A Cloud owl's running work no longer stops with "storage was briefly unavailable" when a
  backup, recovery, health or release tool opens the shared database beside the running
  controller. Opening it set the schema up again, which locks the tables even when nothing
  changes, and work waiting behind those locks gave up. Those tools now only read that the
  database is set up for their release; only the controller's own start sets it up.
- Owl and browser tool descriptions say each rule once, in fewer words, so an owl's tools take
  less of the model's window (an owl with every feature 4-7% less) and leave room for a connected
  app's tools on a 128,000-token window; a test bounds their size so it can't grow back unnoticed.
- Owl tools take another 3-5% less of the model's window. The routine tools (create, propose and
  edit a routine, and propose a setup) say the time-zone rule once instead of in every timing
  kind, no longer list the single weekday kept only for routines saved before multi-day weeks,
  and drop the OpenAPI "discriminator" a model reads nothing from; their longest texts and four
  computer tools' say the same rules in fewer words. The size bounds are lowered to match.
- Several reads an owl asks for at once (web searches and pages, its files, memory, notes and
  history) run side by side, so four pages take about as long as the slowest one; any other step
  still runs alone and in order, and Stop ends the turn without waiting for reads in flight.
- Reads an owl runs side by side are checked by the repeat guard exactly as if they ran one by
  one: a read asked right after another is never taken for a back-to-back repeat (before, a
  rare turn stopped one step early), and a read refused for failing the same way again waits
  for the reads before it, so one of them working lets it run once more.
- An owl's next turn in a long chat starts right away: a few seconds after a turn ends, while the
  owl is idle, it writes the summary of its earlier chat and sorts the memories saved since, so the
  person's next message no longer waits for them. A message sent before that is done is answered
  as before, and nothing written from a chat that changed meanwhile is used.
- Memories the person adds, edits, approves, undoes or deletes in the app are sorted the same
  way a few seconds later, while the owl is idle, so its next turn no longer starts by sorting
  them.
- Owls search, filter, page and follow links on websites without waiting for a model review when
  the page's own HTML proves nothing leaves the page: typing into a search field, filling and
  sending a form that submits with GET to the page's own site, and following a plain link. Each
  such step is recorded as settled by the page's structure. Everything else (POST forms, GET to
  another site, rich-text editors, password, payment, personal, file or free-text fields, links
  that run script, download, ping or open a new tab, inline or framework script on or around the
  element) is reviewed as before, and "ask first" rules and reviewing every step yourself still
  win. The form details the reviewer sees now follow HTML's own rules too: Enter in a field uses
  the form's default button, and addresses are read against the page's base address.
- A Cloud owl's computer stays when a step that only reads it (a page, the screen, the clipboard)
  gets no complete answer, or when its browser refuses invalid input; only a change whose outcome
  is unknown still retires it. Each answer that does not arrive whole is recorded for support as a
  `computer_receipt_unconfirmed` task event: Azure's HTTP status and error code, the timeout or
  allowance crossed, the guest command's exit status, how much output arrived and whether it was
  cut, the time taken and, when the computer gave no answer, its memory and whether its
  dispatcher still runs. Never the request or its output.
- A Cloud owl reads long pages in its own browser. Azure returns at most 1 MiB of a command's
  output and stops the command beyond it, so a heavy page's snapshot (a long article, in any
  language) never arrived and the read was lost. A reply larger than the provider declares it
  returns is now kept privately on the computer and read in parts, each part asked for again if
  it is lost, and the whole is checked against its size and SHA-256 before use. This works with
  every computer image already published; the request itself still runs once and is never
  replayed.
- A Cloud owl's computer no longer shuts its browser and desktop when a request's answer comes
  after the host stopped waiting for it, or when a request never arrives whole: the computer's
  dispatcher drops that answer (the host already treats the outcome as unconfirmed) and keeps
  serving. A replayed request still ends it. Takes effect with the next Cloud computer image.

## 0.18.1 - 2026-11-23

- GLM-5.4 is a reviewed model on the Z.AI GLM Coding Plan connection and the default for new
  Coding Plan setups: 1M context, 128K output, reads images, and thinks at low, high or max
  (max by default) like GLM-5.3. Chats, the desktop app's model picker and owls on a Coding Plan
  connection offer it, and owls send it browser screenshots. It is offered only on the Coding
  Plan, where Z.AI serves it; GLM-5.3 and GLM-5.3-Flash stay available.
- Every model call an owl makes says what it was for (its `model_started` event carries the call id
  and a fixed purpose: the turn's own step, an action review, a reply check, a summary, memory
  sorting, a research helper, a picture, computer work, a coding job or a peer's answer). The owls
  benchmark uses it to show where a turn's time went: model calls by purpose, tool steps by kind
  and the service's own time, which never overlap and add up to the turn's time, plus the wait
  before the turn's first step and the first browser or computer step. Older runs are re-scored
  from the task records they saved.
- A Cloud owl's computer that fails to wake from sleep goes back to sleep instead of staying
  "waking up": its record says what the provider confirms (asleep, gone, or still pending when the
  provider can't tell yet), with its memory kept. A stuck "waking up" record held a Cloud computer
  slot and kept Cloud maintenance and updates waiting until that owl's account restarted.
- Windows sandbox qualification (`scripts/qualify_windows_mxc.py`) accepts a blocked loopback
  connection that times out instead of being refused, but only with proof that the sandbox denied
  it.
- Engine CI runs its tests on four processes, and a release counts the release pull request's CI
  when the merged files are the same, so publishing no longer waits for another full test run.
- Owl behaviour is checked by scripted-model scenarios (`scripts/qa/owls_scenarios`) that run without
  calling a real model.

## 0.18.0 - 2026-11-21

- Alysis Code no longer hands its turns to an outside command-line agent: the built-in delegated
  runtime that ran another company's CLI in place of Alysis Code's own agent is removed. The
  delegated-runtime interface stays for installed plugins only. A saved setup that still selects
  the retired runtime moves to the same subscription through Alysis Code's own agent (also for a
  custom executable or an install that asked to keep it), and the retired settings are dropped.
- The agent's identity rule is general: it never claims to be another company's model or
  assistant, or to be made by the company behind the configured model or provider.
- Feedback reports with logs include the chat's recent failure records (`terminal_error`, `error`,
  `warning`, `llm_call_retry`, `turn_outcome`; type, time and payload only, redacted, at most 30
  records and 20,000 bytes), also for a chat that is not open, read from its saved log.
- A heavy web page no longer retires a Cloud owl's computer when it is only read: the host admits
  the largest page reply at worst-case escaping; a read that is still too big says to read the page
  in parts with `browser_source`, and a step that changes something and gets no complete receipt is
  reported as not confirmed and never replayed. The browser view falls back to the page's text when
  its snapshot is too big.
- Deleting a Cloud owl works while its computer is awake: work that is running answers `409`
  ("Stop this Owl's work before deleting it."), the owl's desktop and browser sessions end and its
  computer is recovered before the delete, and a computer still settling answers `409` to try again.
- An owl's reply says how its routines are now: every step reads the routines the turn saved,
  changed or suggested (a routines note), a routine that changes while the owl writes is restated
  after the latest tool results and the response is written again (at most twice), and the tools
  never call a routine on unless the note says so.
- Owl, browser and desktop tool schemas no longer carry labels that repeat each name (owl tools
  about 9% smaller), and `check_back` and `list_files` describe their inputs once.
- Workspace skills and settings reach the desktop app and editors without loading a chat session;
  skill bundles are inspected in one pass, and MCP and HTTP clients load only when used.
- Windows file work in the contained file worker starts faster (bundled Git files are verified
  concurrently, only the tool installations the worker needs are admitted, version and capability
  probes skip Git admission) and a worker that times out reports the job it was running.
- Editor streams publish events in sequence, tell the client when a provider attempt restarts, close
  when a reply only repeats itself and end at the Responses stream's terminal event; ordinary chat
  keeps a redacted diagnostic when it salvages a provider failure.
- Provider profiles survive concurrent settings writes from the desktop app; approvals and file
  results keep primary workspace paths portable; a browser start page that cannot be opened is
  refused before its approval card, which shows the managed browser's origin.
- Saved speaker notes are checked before delivery, later requests reuse saved artifact ranges, an
  unresolved verification failure is explained from recorded evidence, bounded workspace listings
  no longer resolve ignored files, and fixed interpreter file operations on Linux use the system PATH.
- Cloud hosts metered by a separate service start without a billing connection.
- Owls answer questions about the data in their Library with one read-only SQL query
  (`query_tables`, offered with files on): delimited text (CSV, TSV, other delimiters sniffed
  from the content), a JSON list of objects or an Excel workbook (a table per sheet) becomes a
  table in a private in-memory SQLite database for that call, with simple table and column names
  listed beside the original headers. Only a SELECT runs (no ATTACH, PRAGMA or writes), for at
  most 20 seconds and up to the task's Stop; at most 500 rows and about 40,000 characters are
  shown and the rest counted. It counts as reading for routines and restarts.

- A routine can think with its own model (capability `routine_models`, schema 51): one its owl's
  place offers, set with `PUT /v1/bots/{id}/schedules/{id}/model` or given by the owl in
  `create_schedule`/`edit_schedule`/`propose_schedule` (only an offered id); each run uses the
  model its routine had when queued, by the owl's fallback rules, and a move keeps it where the
  other place offers it. The owl list's `now_doing` also carries the browser step's `variant`.
- An owl's finished, checked reply is no longer turned into a failure by what happens when its
  computer is released: a computer that refuses to save its browser storage (typed now, with
  the real error type in `computer_operation_rejected`), or storage that fails that save, keeps
  the owl's last saved browser storage, still saves the computer's files and retires it
  (`browser_state_not_saved`); any other release failure after the reply leaves the handles to
  the reaper and says so (`computer_cleanup_pending`, `after_reply`). A lasting browser profile
  keeps Chromium's disk caches outside the saved storage, and a frame that leaves the page while
  it is read (Chromium's -32602) is shown as `- frame [unavailable]` instead of failing the
  observation or a navigation; newer owl computer images.
- An owl can think with any model its connection's catalog offers the person, not only the
  connection's default: on this computer each saved connection also lists, as
  `<connection>/<model>`, the account's models on the account gateway (the plan's catalog, open
  where the gateway serves them; others listed closed with why) or the reviewed models of the
  provider it was made from, each with its declared image input, context window and reasoning.
  It thinks through the same connection with only the model changed. A catalog model no longer
  open to the person gives way to its connection's own model with a `model_fallback` notice, and
  a moved owl keeps its model where the other place offers it (`owl_move_model`).
- Owls can make and change pictures: `create_image` and `edit_image` (capability `owl_images`) use
  the engine's own image generation, are offered only with the owl's files on and a model
  connection that declares image generation (`image_generation` in `GET /v1/models`), count as the
  task's own calls, say plainly when the image service refuses for a usage limit or credits, and
  save each result as a new Library file or version with a file card; Stop mid-request keeps
  nothing.
- Word, Excel, PowerPoint and PDF files the engine makes (and owls' `create_document`) can hold
  charts: column, bar, line, pie and scatter, from one chart element in every format. Office
  files get native, editable charts (Word's with its own data workbook); a PDF draws a ```chart
  block as a vector chart in the document's fonts. Inspection lists a file's charts. An Excel
  sheet with charts prints with no chart cut by a page, also where the workbook's font is
  missing and the program printing it draws the columns wider (LibreOffice without Calibri).
- On a newer owl computer, an acting browser step (click, typing, a choice, a key, a check, a drag,
  an upload, answering a dialog) says what the website itself reported while it ran and while the
  page was observed after it: `page_reported` lists the site's own document, XHR and fetch requests
  that failed or answered 400 or above (method, path without query with ids as `:id`, status or
  Chromium's error name; at most five, the rest counted) and counts uncaught script errors. Never
  queries, bodies, headers, cookies, console text or another site's requests. The reply checker gets
  these steps as `browser_page_reports`, kept when a result moves to storage or into a progress
  record, and holds a reply that says such a send worked against them. Declared as `page_reported`
  (browser `page_report`); older images report nothing.
- Owls come back to a chat later by themselves instead of waiting inside a turn: `check_back`
  (capability `check_back`, schema 47) starts one new turn in the same chat at a time, or sooner when
  a page shows or loses a text, a Library file arrives or the owl's other work ends, checked by the
  service without a model; the chat lists waiting ones with Cancel (`GET /v1/chats/{id}/check-backs`).
- A turn cut off by an app restart (update, quit, crash or sleep) starts again once, told so,
  when nothing it did reached outside the owl's own records; one that acted, or may have, is
  interrupted as before and its failure names the step (`not_rerun`, `step`; `restarts`,
  schema 48; capability `restart_reruns`).
- A routine's run that checked and found nothing new stays quiet: the owl ends it with
  `nothing_to_report` (offered only in routine runs; refused after a step that changed
  something), so it posts no reply and sends no notification, and the routine's history says it
  checked, with the time (`nothing_new_at`, capability `quiet_routine_runs`).
- A reply the model's output limit cut off is no longer published or acted on, with any
  provider: an owl's chat turn, computer work, research helpers and peer replies record the call
  as incomplete (`output_cut_off`, naming only the tools it was writing), run none of its calls,
  tell the model to continue shorter and in parts, and give up with the usual plain reason after
  two; the next call may use more of the model's catalogued output ceiling, once per turn.
  Coding work gets such a reply as cut off, and the reply checker treats a final reply that only
  announces work still to do as an omission.
- An owl stuck repeating itself stops instead of using up the allowance (`bots/repeat_guard.py`,
  chat turns and work on its computer): a call (tool plus canonical arguments) that failed the
  same way 3 times is not run again (`{"error", "executed": false}` says why and what to do
  instead) until another step works; the same successful result 3 times gets a `repeat_notice`;
  about 10 identical attempts (only back-to-back ones for a successful result) end the turn as a
  `model` failure. Routine runs, peer exchanges and work off the reply loop use 2/2/6. A result
  with an image is a fresh look and never counts.
- A call to a tool the current step does not offer (often one from an earlier turn) is told so,
  with the tools offered now, instead of "Invalid tool arguments."
  (`bots/tool_errors.ToolNotOffered`, `executed: false`); real validation errors keep their
  `validation_errors`.
- A response is discarded for a memory change only when what it may rely on changed (approved
  memories' id, status and content, and notes the person wrote), at most twice per turn or
  computer session (`MEMORY_DISCARDS`). Memory index scopes and notes written by the owl's own
  running work no longer cost a charged call; they reach the next step.
- A rate limit no longer ends a chat or background turn when the provider says to wait 20-120
  seconds: the turn waits (Stop ends the wait), up to 240 seconds of such waits per turn or
  computer session (`PROVIDER_ASKED_WAIT_SECONDS`, `PROVIDER_ASKED_TURN_SECONDS`). The wait is a
  `provider_retry` step with `provider_asked` and a `message`; longer stated waits fail as before.
- An optional tool argument a model leaves as `null` or an empty string takes its default when
  that value would fail its check (`models.tool_input`: owl, browser and computer tools); an
  empty value a field accepts is kept. A reply that is a tool call written as text
  (`<tool_call>…</tool_call>`, `<function=name>…</function>`, or only a JSON object naming an
  offered tool) is made as the real call when it ends the reply and names a tool offered now
  (`bots/text_tool_calls.py`, chat and computer work); other such markup is never published,
  the model is asked once for a real call, then the turn ends as a `model` failure.
- Refusals say plainly that nothing was done and how to send it again: a value longer than a
  tool takes names the field and its limit and says to shorten or split it
  (`tool_errors.invalid_arguments`, with `limits` and `executed: false`; computer work now gets
  the same structured result instead of the raw validation text); a `computer_run` that timed
  out or printed too much carries a `note` that it may have partly run and to use
  `computer_launch` or a file; a file over 50 MiB is a `LibraryCapacityExceeded` ("Nothing was
  saved", so computer work can split it); peer exchanges over their text allowance say nothing
  was sent.
- Long owl tasks no longer fail when their requests outgrow what the model's route admits: chat
  turns, background and routine work, work on the owl's computer, coding work and research helpers
  also measure each request with the model client's own wire measure (`request_capacity_ratio`, the
  hosted gateway's byte bound; 0 elsewhere) and make room at 90% of it as they do for tokens, and a
  call refused as too long (`context_length_exceeded`, `hosted_request_too_large`) makes room down
  to 70% of the refused request and is sent again, at most twice a turn, recorded as a
  `context_window` step with reason `request_too_long`; a third refusal fails as before.
- On a newer owl computer, owls have fuller hands: `computer_run` waits up to 300 seconds for a
  command (in short requests, so Stop ends it at once; the computer stops it at its limit itself),
  `computer_launch` keeps a process's latest 256 KB of output for `computer_process` to read from
  a byte offset (`output_from`), `computer_pointer` double-clicks, right-clicks, hovers and drags
  at pixels or at an element's ref, `other_windows` gives every open window a ref for
  `computer_focus_window`, and `computer_read_clipboard` returns the clipboard's text as untrusted
  data (never what the person typed while in control). Each is offered only while the running
  computer declares it (`long_commands`, `process_output`, `pointer`, `windows`, `clipboard`);
  an older image keeps today's tools, bounds and requests.
- Owls' browsers go back, forward and reload (`browser_history`, reading; a page that came from
  sending a form is never reloaded, so no form is sent twice), right-, middle- (links only),
  double- and triple-click (`browser_click`/`browser_visual_click` `button`, `clicks`; the
  browser's own menu stays closed), choose several options of a list (`browser_select_many`),
  show one element or the whole page as an image to image models (`browser_screenshot` `node`,
  `full_page`, for looking only), and answer a file chooser a click opens with a Library file
  (`browser_choose_file`, approved like an upload). Offered only by owl computer images that
  declare them (`history`, `click_options`, `select_options`, `page_images`, `file_chooser`).
- Owls with many connected apps no longer send every app tool with each request: when a turn's
  list passes 96 tools, its schemas a quarter of the model's declared window, or (on a route with
  its own admission bound) the instructions and tools half of that bound, the apps' tools are
  reached through `tool_details`/`use_tool` with the same approvals and receipts, and, if that is
  still too much, every tool but the everyday ones; each turn records its mode in a
  `tools_offered` event.
- A message waiting for a working owl can be sent now (`PATCH /v1/tasks/{id}/queued` action
  `steer`, capability `queued_message_steer`): the running turn reads it as the person's own words
  at its next model round and holds a reply that was about to go out; schema 49.
- Owls remember what the person says in passing: once an owl's own chat has been quiet for two
  minutes after a checked turn, one bounded model call without tools (on the owl's model, within
  the allowance) reads only the person's own words since the last read and keeps at most five
  durable facts, each only if its quote is in the person's message and it isn't saved already;
  an update replaces the memory it names. They are kept with Undo under the reply they quote
  (`captured: true`, capability `memory_capture`, schema 50), never from replies, tool results,
  web pages, routines or rooms, and a new message, archiving, deleting or memory off cancels a
  read. Once a day exact duplicate memories are merged through the same replace path, with Undo.
- An owl's working line and steps can follow its task as they happen: `POST /v1/tasks/{id}/events`
  (capability `live_task_events`) answers as soon as the task has new events, or empty after a
  wait of up to 10 seconds, for the task's owner only. Progress only: the reply never streams, and
  the reply checker's verdicts and suggested next messages come with their data withheld.
- Owls can install the Python packages a job needs on their own computer: `pip install` in its
  shell reaches the declared package index (`bots/package_indexes.json`, PyPI) through a guard
  that admits only those hosts over TLS, and nothing else; packages stay inside the owl's
  computer and installs are approved like any other command there. Computers declare it in
  their command receipts (`package_indexes`), only on an image with the guard and pip (the
  Cloud image adds pip); older images keep a fully offline shell. The npm registry stays out:
  it accepts uploads on the host it serves installs from.
- On a newer owl computer, owls read a form inside another site's frame in that site's own
  process, so a card number typed in a payment frame is paying and a password in a sign-in frame
  is signing in, in any language (an older computer, or a frame over the read's limits, still
  waits for the person every time). A step can confirm the question it opens itself (Delete,
  then Are you sure?) when the request means yes: its review and approval card show that it also
  says yes, and it accepts only that one question, from the site it acts on, never one the page
  asked before the step (that stops the step with nothing sent). A dialog from another site's
  frame is checked and reviewed as that site's and answered only in that frame. A pending
  approval carries the `effect` that made it wait (schema 46).
- Owls read the windows of their computer as text: on a computer image with the accessibility
  bus, observing also returns the focused window's elements, one line each (role, name, states
  such as checked or disabled, a field's text; a password shows only `[private field]`), with
  refs that stay with an element while it lives and a clear "Stopped at…" line when a window is
  too big. `computer_element` activates, fills, selects or ticks one by its ref through the
  application's accessibility interface, else by clicking its centre, and sends nothing (observe
  again) when it closed or changed. A model without image input observes (the element view
  alone) and presses keys there. Offered only while the running computer declares it, so older
  images keep today's tools; approvals are unchanged. The computer images add `at-spi2-core`,
  `python3-gi` and `libreoffice-gtk3`.
- Owls can look into several separate questions at once: `research_helpers` sends up to three
  read-only helpers in parallel, each with one question (and links to start from). A helper only
  searches and reads public pages with the owl's own model at work strength, within six model
  calls, ten web steps and three minutes, and reports facts with the link each came from and
  what it could not find, in its question's language; a link counts as opened only if the helper
  read it, and a progress record keeps exactly those. Helper calls are the task's own calls and
  always leave two for the owl's answer; Stop or a used-up allowance stops them and the owl gets
  a plainly partial result. Offered with web lookup to a model that calls tools; the task's
  activity shows each helper, what it looked into and how it ended.
- Owls keep playbooks: after a run that worked and whose reply passed the reply checker, an owl
  may keep a short procedure for that job (when to use it, steps, pitfalls met, one check that
  proves it is done, and the tools the run used, from its receipts) with `save_playbook`; later
  turns and routines see an index and read one with `read_playbook`, and a better run saves a new
  version. Nothing is kept from a failed, stopped or unchecked run. At most 20 per owl, three
  earlier versions each; Undo restores the version before. `/v1/bots/{id}/playbooks` lists,
  reads, undoes and deletes them (capability `owl_playbooks`, schema 45); they move with the owl
  and are erased with it.
- Owls use websites for the person's own request without a card per site: reading, scrolling,
  searching, filtering, paging and filling in fields go ahead on any site the request needs.
  Every input still passes the action review, and a step that sends, posts, pays, books, signs
  in, deletes, uploads or submits personal details waits for the person's approval (password,
  payment-card, file and filled contact fields are read from the page's HTML; the reviewer
  names any other effect, and asks when it can't). Routine runs keep their declared sites, Do
  it cards for a site work as before, and without the action reviewer input still needs a card.
  Filling, key chords, ticking boxes, dragging and answering a page's dialog follow the same
  rule (the reviewer reads the dialog's text); a field inside another site's frame is judged by
  that frame's own form, and when the owl's computer can't read it the step waits for the person.
- Owls fill form fields and check what they hold, check and uncheck boxes, press shortcuts,
  hover to open menus, drag and drop, wait for a page to show something, answer a page's pop-up
  question, and reach fields and buttons inside embedded frames (such as a payment form), on an
  owl computer that has these new browser abilities; older owl computers keep today's tools. A
  page's pop-up question no longer stalls the owl: it reads the question and answers it as
  website input, under the same permission and review as a click.
- Owls think at work strength in every turn, when they work on their computer and in coding
  work: the model connection's own reasoning effort when it sets one (a connection set to
  "auto" sets none), otherwise medium for a model that declares reasoning in the model
  registry, otherwise none. The connection's own setting is never changed. Coding work
  survives a temporary model provider error: the controller answers `503` with `retry_after`
  and the worker sends the step again (at most three times in a row, each attempt charged to
  the job's allowance); a worker from before this change behaves as before.
- Owls make, change and check Word, Excel, PowerPoint and PDF files without their computer:
  `describe_document_format`, `create_document`, `inspect_document`, `edit_document` and
  `check_document`, built on the engine's own office operations in a per-task scratch folder.
  A file reaches the owl's Library only when no check failed; a check that can't run on this
  computer is reported as not checked, never as passed. Offered when files are on and the engine
  has the format's libraries; the private computer stays for other files and applications.
- Owls read web pages as a page view: one line per element from the browser's accessibility
  tree (role, name, state, value, link address), about 20,000 characters, with refs that stay
  usable while the element is on the page and are checked against the page before every action.
  `browser_source` reads on in 20,000-character parts. The DOM view remains as a fallback, and
  an observation says when and why it is used.
- A long owl turn whose own steps fill the context compacts its finished steps into a progress
  record and carries on instead of stopping: a summary from the engine's compactor, the steps'
  receipts (links opened, file and card ids, outcomes) copied by the service, and the exact steps
  kept for `read_tool_result`. The summary call retries temporary provider errors, and the reply
  checker counts a progress record's receipts as evidence.
- Owls' standing guidance is short named sections that say each rule once. Each turn is offered
  only the tools it can use; a model whose declared context window is under 100,000 tokens gets
  a short list plus `tool_details` and `use_tool`, which run a hidden tool through the same
  checks. Owl model calls use the engine's prompt cache, keyed to each owl.
- PDFs that Work and owls make can now contain Chinese, Japanese and Korean text, which wraps
  inside the page instead of failing; these characters print in regular weight, even in bold
  text and headings.
- Owls now use the engine's built-in skills (research, code review, debugging and more) while
  they work on their computer. Every session offers a skill only when it has each tool the skill
  names, so an owl is never pointed at a tool it doesn't have; the document and file skills built
  on the desktop app's own tools stay in Work and Code. A skill lists the tools it needs with
  `uses_tools` in its SKILL.md.
- Each owl in `GET /v1/bots` carries `next_routine_at`: when its next routine run is due, from
  its routines that are on and the retries of failed runs (capability `next_routine_at`). While
  a plan or usage limit holds a routine, its first run after the limit frees up counts. Paused
  routines and archived owls never count, and a time already past stays until the run starts.
  The desktop app keeps the computer awake shortly before it, so routines on this computer
  aren't missed because it went to sleep.
- An owl can offer to make a need the person shows repeats into a routine (capability
  `routine_suggestions`, schema 44). `propose_schedule` now saves its suggestion as one card
  under the reply (task `routine_suggestion`: what it does, when, and what it uses) as well as a
  draft in Routines; nothing runs until the person answers it with
  `PATCH /v1/bots/{id}/routine-suggestions/{id}`: `turn_on` (with a `request_id`, so sending it
  again turns on one routine; the person's own name, job or timing; and `allow`, exactly what the
  card showed when the routine uses the owl's computer, browser or websites) or `decline`, which
  removes the draft and remembers the decline by a Unicode-normalized, case-folded fingerprint of
  its job and timing so the owl never offers it again. The owl offers one only while answering the
  person's own message (never in routine runs, file events, peer exchanges, first hellos or
  another answer), one waits at a time (a newer one replaces it), and a routine it already has is
  refused. Open suggestions stay out of Needs you. Suggestions move with the owl (record kind
  `suggestion`, sent only to a place that lists the capability) and are erased with it.
- Rooms: one conversation with two to six of the person's owls in one place (capability
  `owl_rooms`, schema 44). `/v1/rooms` makes, lists, renames, changes and deletes rooms (deleting
  a room never deletes an owl); `POST /v1/rooms/{id}/messages` writes in one. The owls
  @mentioned answer, in the order mentioned (names in any script, matched case- and
  accent-insensitively), else the owl picked, else the one that answered last; each answers as a
  normal turn of its own, one after another, reading the room's recent messages labelled with who
  said them, where other owls' words grant nothing. Owls never start each other's turns. A room is
  read and marked read like a chat (`/v1/chats/{id}/page`, `/read`); its turns carry their
  questions, approvals and suggestions, and Needs you names the room. An owl that is deleted or
  moves leaves its rooms; an owl's own chat, history and moves leave rooms out.
- An owl offers choices with its question only when each choice fully answers that question, and
  none when the answer is open (a place, a name, a date, an amount), so the app shows a field to
  type in instead of choices that answer something else. Both the reply guidance and the
  `ask_clarification` tool say so.
- Pin an owl to the top of the list, archive it, or duplicate it (capability `owl_organize`,
  schema 43). Owls carry `pinned_at` and `archived_at`, set with `PATCH /v1/bots/{id}/organize`
  without touching the owl's setup. An archived owl keeps everything, but its routines and file
  events rest and Needs you leaves it out; work the person starts for it brings it back, and its
  routines go on from their next time without replaying what they missed. `POST
  /v1/bots/{id}/duplicate` makes a new owl with the same setup, look, apps and approval mode
  (and, if asked, its approved memories), never its chats, files, routines or sign-ins; a
  retried duplicate with the same `request_id` makes one owl. Archived owls count toward the
  30-owl limit.
- An owl can move between the person's places, this computer and Cloud, keeping its setup and
  look, approval mode and rules, the apps it may use, its chats (messages, replies, steps,
  attached files, reactions, messages changed or cancelled before they started, and what was
  read), memories, working notes with their history, routines and
  file events, and every version of its Library files (capability `owl_move`, schema 43). The
  desktop app reads it page by page (`GET /v1/bots/{id}/move`, `POST …/move/export`), the other
  place takes the pages into a hidden copy (`POST /v1/owl-moves`, `…/pages`), files travel
  through the ordinary resumable uploads, and `…/complete` checks every file by size and SHA-256
  before showing the copy. The original is deleted through the ordinary delete path
  (`POST …/move/finish`) only if it didn't work or change meanwhile. Routines and file events
  arrive off (`pause_code` `moved`) and ask again for what they may use, so nothing runs in both
  places. A retried move with the same request id never makes a second copy; every part is
  validated as untrusted input, and a move nobody finishes is cleared after a day.
- A person can ask an owl for another answer to their latest message from its reply
  (`POST /v1/tasks/{id}/regenerate`, capability `regenerate_reply`). The new answer is a turn of
  its own that reads the person's message and files again, with the answer it replaces as
  reference data; the chat keeps both, and later turns read only the newest finished answer. Only
  the latest finished reply to the person's own message can be answered again, never while the
  owl works, and the same `request_id` returns the turn already asked for.
- Conversations and their pages carry `read_at`, when the person last read them, so the app can
  show where the messages that arrived since begin.
- A message the person sends while their owl works can be changed or cancelled until the owl
  starts it (`PATCH /v1/tasks/{id}/queued`, capability `queued_message_edits`). Each such
  message's task carries `queued_message` (`revision`, `editable`, `edited`, `withdrawn`), and
  every task carries `started_at`. A change keeps the message's files; a cancelled message
  leaves the conversation and the owl's context. A change and the owl starting the message never
  both happen: the answer's `outcome` is `edited`, `cancelled`, `started` or `changed`, and the
  same change again gives the same answer (schema 43).
- Thumbs up or down on an owl's reply, with an optional short note
  (`PUT/DELETE /v1/bots/{id}/messages/{id}/reaction`, capability `reply_reactions`); the reply's
  task carries `reactions`. Later turns of that owl read the newest reactions in their task
  state within a fixed size, labelled as the person's feedback and never as instructions.
- The Liberation Sans fonts used for PDFs now ship with their own license, the Liberation
  Fonts license (GNU GPL v2 with Red Hat's font exception), instead of the newer fonts'
  SIL Open Font License text.
- The sandbox image's Go toolchain is 1.26.11, which fixes CVE-2026-97054 (an HTTP/1 server
  using `MaxBytesReader` could crash when its handler reads the body while writing headers).

## 0.17.3 - 2026-11-18

- Add optional anonymous activity counts for the CLI, off by default: `ALYSIS_USAGE_METRICS=1`
  counts the days a run or chat task is started, with a random installation identifier, and
  `DO_NOT_TRACK=1` turns it off. No prompts, paths, host names, account details or credentials
  are sent, engines started by the desktop app are not counted, and a request never holds up a
  task.
- Fix the picomatch ReDoS advisory (GHSA-fc5q-39xc-vjpf) in the sandbox image's npm and the VS
  Code extension's build: both use picomatch 4.0.7 rebuilt with the upstream parser fix
  (`4.0.8-alysis.1`), with its matcher and hostile-input checks run in the image build.
- On Windows, contained file reads, writes and edits run in fixed workers started directly inside
  the MXC sandbox, whatever folders commands may reach, and each worker loads only the code it
  needs.
- The desktop app reads the chat commands from the engine's capabilities at startup
  (`chat_commands`), and its capability and version probes no longer load the terminal interface.
- About me: what the person wrote about themselves, shared by all their owls. The app writes
  it to each place (`PUT /v1/settings/about-me`, capability `about_me`); every turn reads it,
  labelled as the person's own words and apart from each owl's memories, within a fixed token
  budget that leaves out the last facts when it is long. Owls may suggest adding a fact the
  person stated in a chat; nothing is added unless the person accepts it.
- Each owl uses only the desktop app's plugins the person leaves on for it (`GET/PUT
  /v1/bots/{id}/plugins`, capability `owl_apps`). New owls and owls from before have every
  connected plugin on. A plugin switched off for an owl isn't offered to it in any turn, and a
  call already chosen is refused before anything is sent, with a coded refusal (`app_off`).
- An owl can ask for an app its request needs that is off for it or not connected
  (`need_app`, by the app's id): the task's `app_needs` carry the card, Needs you lists it, and
  turning it on or connecting it (`PATCH /v1/bots/{id}/app-needs/{id}`) carries the request on
  as a turn with no new message. The desktop app's catalog may name every app owls could use
  (`apps`).
- Routines can use the owl's offline computer, its online browser and named websites. The owl
  declares what a routine needs (`needs`: `offline_computer`, `online_browser`, `sites`) when it
  creates, suggests or edits it; the person allows exactly that once for the routine
  (`PUT /v1/bots/{id}/schedules/{id}/access`, optionally turning it on and running it now), and
  each run uses what was allowed when it was queued, without a card. A run that asks for more
  pauses its routine (`pause_code` `access`, with the request in `access.requested`) and shows in
  Needs you. A changed job or needs asks again, `DELETE …/access` revokes from the next run, and
  deleting a routine or its owl deletes what was allowed. Website actions that need review still
  ask, and peer reports and activations still get no computer (capability `routine_access`,
  schema 42).
- An owl keeps the look the person picked for its face: its colour and the background behind it
  (`color`, `background`, capability `owl_looks`). Set when it is made or later, a look is a label
  like the name and changes at once even while the owl works. A change that leaves a part out
  keeps it, so older apps renaming an owl don't reset it; null goes back to the app's default.
  Owls and Needs you items (`bot_color`, `bot_background`) carry it.
- Each owl can think with a model of its own (`model`, capability `owl_models`, schema 43), picked
  from the models its place offers (`GET /v1/models`, with each model's declared image input and
  context window): on this computer the person's saved model connections, in the Cloud the
  service's own model and the others it offers on the same endpoint (`Settings.models`,
  `ALYSIS_BOTS_MODELS`). Null is the place's own model. Every turn of the owl (chat, routine runs,
  first hellos, carrying on, background work, its answers in exchanges with other owls, a coding
  worker's calls) thinks with it, with the context and reply allowances its capacities give. When
  the place no longer offers it, the turn fails with failure kind `model` and says so, a routine
  pauses (`setting`), and nothing thinks with another model instead. Like a look, it changes at
  once and a change that leaves it out keeps it; picking a model the place doesn't offer is refused.
- Owls know the person's local date, weekday, time and time zone on every turn,
  including routine runs, first hellos and exchanges between owls, so "today",
  "tomorrow" and "9 AM" mean the person's own. The app sends its computer's time
  zone (`PUT /v1/settings/time-zone`, capability `time_zone`); a new zone applies
  from the next turn. Without one, owls say they are working in UTC.
- Daily and weekly routines an owl sets up use the person's time zone unless they
  name another; an edit keeps the routine's own zone.
- Say why an owl's turn stopped: a failed or interrupted task carries `failure` with a closed
  `kind` (`sign_in`, `model`, `plan_limit`, `computer`, `network`, `service`, `task_limit`,
  `unknown`), decided where the turn fails from structured data, never from error wording,
  plus the model service's status and code when it answered (capability `task_failure_kinds`).
- Creating an owl takes an optional `request_id`: sending the same create again returns the
  owl already made instead of a second one, and the same id with other details is refused
  (capability `bot_create_request_id`).
- A conversation's tasks list the actions a person approved or declined (`decided_actions`),
  without the review screenshot, and a plugin step records its effect label.
- Read an owl's conversation a page at a time (`POST /v1/chats/{id}/page`, capability
  `conversation_pages`): the latest messages with their tasks, earlier pages on request, and
  polls that return only what changed, so long chats open and refresh quickly.
- List everything waiting for the person across their owls in one read
  (`GET /v1/needs-you`, capability `needs_you`): questions, approvals, suggestions, help on an
  owl's computer, routines that paused or wait to be turned on, and unseen failed turns.
- Search an owl's messages in any language: matching is Unicode-normalised and case-folded,
  and when nothing matches exactly it also ignores accents, full- and half-width forms and
  spacing. The app's search shows the words around each match.
- Skipping an owl's question no longer stops its work: the owl carries the request on
  without the answer, picks sensible defaults and says which, unless the person has asked
  something newer since.
- An owl sets itself up from the person's own description of the job: its new
  `propose_setup` tool puts a one-line purpose, working instructions and an optional routine
  on one card under its reply (the task's `setup_proposal`, and a `proposal` with
  `setup: true` in Needs you). `PATCH /v1/bots/{id}/setup-proposals/{id}` applies it, with
  the person's own changes, or declines it (capability `owl_setup`). Apply changes the
  purpose and instructions through the owl's update path and saves the routine as a draft
  the person turns on, in one step; the same answer twice makes one change, a card made
  before the owl's setup last changed is refused, and a setup the person said Not now to is
  never proposed again. Only the person's own request in the chat can lead to one.
- See the sites an owl's browser is signed in to and sign it out of one site or of every
  site (`GET /v1/bots/{id}/sign-ins`, `POST /v1/bots/{id}/sign-ins/sign-out`, capability
  `owl_sign_ins`). The list comes from the browser's own saved storage (its cookies, site
  storage and visited pages), never from page text; signing out of a site removes that site's
  cookies and stored data and leaves every other site as it was. An owl computer image with
  this engine also signs its running browser out at once (cookies and all of the site's
  storage); with an older image, sign-out waits until the owl's computer closes and the answer
  says so (`reason: computer_in_use`).
- Sign-ins a person makes while only viewing an owl's computer are kept for its next browser;
  saving that storage used to fail when no task owned the computer.
- When an owl needs the person on its computer it says what for, as a closed `kind` of its own
  tool call (`human_check`, `code`, `sign_in`, `permission`, `other`). For a human check, a code,
  a sign-in or a permission prompt it first waits a few seconds and reloads the page once (a
  code page is not reloaded), and asks only if it is still blocked. The request and its Needs
  you item carry `help: {kind, site, site_name}` from the browser's page. The owl still never
  types passwords or codes and never solves human checks itself.
- Remove Forge: the `alysis forge` commands, the `/forge` chat mode and its plan views,
  parallel swarm runs, the Forge host protocol, the IDE bridge `forge.*` and `diff.*`
  methods, and the server's Forge jobs. Use chat with the Architect persona to plan, and
  subagents for parallel exploration. Plans and logs that Forge already wrote stay on disk.
- Settings that name a runtime only Forge used (`forge_exec`, `swarm_worker`,
  `conflict_auto_resolve`) are skipped. An MCP server, hook or custom tool scoped only to
  those runtimes no longer runs anywhere; a custom tool scoped only to them is reported as
  invalid.
- Stop offering the merge-conflict review and resolve role models, which only Forge used.

## 0.17.1 - 2026-11-16

- Add the Pro plan to `alysis login`, the terminal interface and the hosted model
  catalog, with Pro's hosted models.
- Show "Between tools" as a model's thinking setting when up-front thinking is off but
  the model still thinks between tool calls.
- Add `alysis limit-reset`: list the weekly resets the account was given, or use one
  (`--use <id>`, asks first unless `--yes`). A weekly reset refills the weekly and the
  5-hour limits at once; credits don't change. The desktop app runs it with `--json`.
- Give a Cloud owl one desktop for Google Chrome and its applications, usable from the
  live view.
- Give owl desktops a compact dock with readable icons, and stream the live view over a
  private, read-only channel.
- Keep track of browser windows a person opened before an owl's first navigation.
- Keep a computer's controls when it resumes from an older owl computer image.
- Build Mac owl computer images that the desktop app downloads on first use, and record
  Google Chrome's notices in Windows images the same way as in Mac images.
- Apply CLI dependency overrides the same way whatever order they are initialized in.

## 0.17.0 - 2026-11-12

- Consolidate Alysis engine-interface documentation under `docs/` and link its
  packaged message schema and conformance fixtures; retain compatibility identifiers.
- Add Alysis Owls (`alysis bots`): assistants with their own memory that work on a
  private computer on this PC or in the cloud, run routines, and stop for approval
  before anything that reaches other people, pays, posts or deletes.
- Let Work and owls use connected plugins. Reads run directly; a change inside your
  own account follows the approval mode; changes that reach other people or can't
  be undone ask every time. An agent can show a plugin's Connect card and uses a
  connected plugin before that service's website.
- Name each command step in the work trace in the agent's own words, in the
  conversation's language, and mark which step titles the model wrote.
- Keep long tasks going past the model's input limit: compact the oldest finished
  steps of the current request, and learn the real limit from a provider's
  "too long" refusal.
- Continue a task when a reply is cut off by the model's output limit, instead of
  failing it.
- Keep a reply the model already wrote when its next response comes back empty.
- Let desktop hosts offer two or three suggested next steps under an answer.
- Size Word table columns to their content.
- Offer image input on every hosted model, with disclosed assistance where a model
  cannot see images itself.
- Restore engine features that the 0.16.3 public baseline left out, while keeping
  every 0.16.1-0.16.3 fix.
- Stage, commit and branch without a separate approval in "Approve for me", on macOS
  and in the Windows sandbox. The operating system keeps a command from changing what
  a later Git would run (configuration, hooks, a rebase); a push still asks a person.
- Let commands in the Windows sandbox follow the approval mode, run the programs on
  your PATH, and use Git in the project they run in.
- Decide a forced folder delete (`rm -rf`, `Remove-Item -Recurse -Force`) through the
  approval mode every time instead of refusing it. A delete of a drive, a home folder
  or a system folder stays refused, and `fs_delete` says when it was given a folder.
- End a finished task without sending the model back to work when its result was a
  commit in a new repository, removed files, or no file change at all.
- Compact chats and runs the same way: whole tool exchanges, oldest first, sized to
  what must be freed, with the request being worked on and the recent steps kept.
- Take a task's requirements and file roles from the model's declaration and from
  facts, in any language, instead of from English phrases in the request.
- Begin every request of an owl the same way, so a provider can cache the
  conversation; what belongs to one task follows it.
- Let the model choose how long a command may run (`timeout_s`, up to 600 seconds).

## 0.16.3 - 2026-11-08

- Install the required `jsonschema` dependency for ordinary CLI installations,
  fixing the first-request crash reported in #46.
- Give the ordinary terminal chat's slash-command menu a dark background and
  green selection, matching the full-screen interface (#44).
- Fix native Windows sandbox startup and cancellation by separating the engine's
  cancellation signal from the helper's process-containment job. Wait for child
  termination and permission cleanup before reporting completion.
- Verify existing protections on system-owned runtime parents such as Program
  Files without attempting to change their permissions; retain explicit deletion
  protection on writable parents.
- Validate release wheels in a fresh virtual environment with runtime dependencies
  only, including a complete first agent turn with a local model-response fixture.

## 0.16.2 - 2026-11-07

- Align the VS Code extension's tested CLI version and documentation with the
  Python package version, fixing the release compatibility check.
- Refresh the sandbox's frozen OS packages and rebuilt npm runtime to address
  newly reported high-severity dependency findings, keeping vulnerability scans
  and authenticated, hash-pinned inputs required.
- Include the linked-chat messaging, structured guardrail denials and editor
  bridge improvements listed under 0.16.1. Version 0.16.1 was tagged but was not
  published to PyPI; its source tag remains unchanged.

## 0.16.1 - 2026-11-04

- Add typed VS Code bridge calls for skill imports and updates, skill and hook
  documents, reviewed plugin descriptors, and completed job output paths.
- Keep host interpreter examples out of native document capability responses.
- Let explicitly linked chats exchange messages and replies across local projects
  while keeping each chat's model, workspace, and permissions. The terminal
  displays sent and received messages with delivery status. See
  [chat messaging](chat-messaging.md) to opt in.
- Record machine-readable reasons for policy, approval, and hook denials in
  engine-owned tool-result metadata. The codes remain available in session logs
  when large tool outputs are stored separately.
- Run public source checks once before the Python test matrix and retain
  test timing reports for each Python version.

## 0.16.0 - 2026-11-01

- Update provider models, reasoning controls, and context limits across CLI
  settings and requests. Keep NVIDIA tool catalogs within request limits and
  preserve conversation history when switching to Reflection.
- Show Beta and Alpha model availability and shared credit usage from the
  account catalog.
- Require separate approvals for GitHub credentials and write actions,
  including continued shell commands and scoped services.
- Improve cancellation, process ownership, retry recovery, and completion reporting.
- Expand desktop bridge, document artifact, and native Windows sandbox contracts.
- Refresh pinned dependencies and installed-package qualification checks.
- Preserve Git rename and copy paths containing ` b/` directory components
  when diff headers require adjacent metadata to disambiguate the paths.
- Recognize Alibaba Model Studio endpoints by owned hostname boundaries rather
  than applying Qwen provider behavior to unrelated custom hosts.

## 0.15.2 - 2026-10-21

- Restore the default hosted API URL so a fresh installation can run
  `alysis login`, read account status, and prepare online feedback without
  environment configuration. Custom deployment overrides remain supported;
  project keys and server credentials are not bundled.
- Add a Windows PowerShell installer that provisions uv and Python, detects
  conflicting installations, and updates PATH for the current and future terminals.
- Clarify PowerShell, WSL, pipx prerequisites, and the account sign-in steps.
- Require a complete simulated device login from the installed release wheel,
  with no cloud environment variables, before publishing Python packages.
- Refresh the sandbox's pinned certificate, curl, and Go security updates on
  both supported architectures, with native image scans and smoke checks.
- Require patched Certifi and Pillow releases and refresh their locked versions
  so new and upgraded installations receive the current security fixes.

## 0.15.1 - 2026-10-15

- Keep the release qualification's simulated stalled provider connected until
  the test completes. Its previous five-second disconnect could report a
  provider failure before the managed deadline on Windows. Deadline and
  process-cleanup assertions remain enforced.
- Include all changes listed under 0.15.0 below. The 0.15.0 tag is preserved,
  but its release qualification failed before package publication.

## 0.15.0 - 2026-10-15

- Expand the terminal workspace with inline diffs, file mentions, prompt history,
  session navigation, integration inspection, planning, review, tool traces,
  structured questions, and clearer subagent progress.
- Add IDE command and skill discovery, explicit skill invocation, mid-turn
  steering, and opt-in reasoning summary events.
- Improve ChatGPT subscription registration, account selection, credential
  refresh, saved profiles, endpoint migration, and reviewed model discovery.
- Add GPT-6.1 Sol presets and model-specific reasoning controls. Preserve
  reasoning choices across settings reloads and separate safe reasoning summaries
  from final answers.
- Recover more reliably from output limits, interrupted streams, provider retry
  exhaustion, and cancellation. Improve caching and provider diagnostics.
- Add approval review and safer command classification, with fixes for Windows
  command execution, macOS image paste, sandbox fallback, and local listeners.
- Clarify hosted-account billing and capacity errors without mislabeling them as
  rejected API keys; direct model configuration guidance to `/config`.
- Remove `/objective` and explicit task-relation state. State the current goal in
  the conversation; steer an active turn when requirements change.
- Stamp builds consistently and persist an installation identifier across client
  sessions.
- Add optional PDF, Word, spreadsheet, and presentation tools through the
  `documents` extra, with path-scoped input and output acceptance checks.
- Add host integration contracts for browser and computer actions, GitHub,
  Google services, open panels, task budgets, and Forge verification.
- Route `forge plan` and `forge run` through the shared host planner and approval
  flow. Machine planning accepts an explicit goal and intent.
- Add account usage/status, reviewed feedback delivery, corporate CA support,
  and safer managed-session persistence on Windows.
- Add `profile check`, subagent settings, bundled Alysis documentation guidance,
  and persona restoration when IDE sessions start or resume.
- Fix Windows `.git/info/exclude` line endings and VS Code provider setup,
  startup readiness, and package inventory checks.
- Align public links and release provenance checks with `AlysisAi/AlysisCode`.
- Keep hosted deployment URLs and project keys out of public source and packages.
  Hosted login, account status, and online feedback require runtime configuration
  through `ALYSIS_CLOUD_API_URL`; see [Reference](reference.md). Other configured
  providers remain available.
- Preserve focused setup actions during streamed sidebar updates and avoid
  repeatedly searching the transcript for static controls.
- Keep background update checks bound to the data directory that scheduled them.
- Repair sandbox dependency locks and server packaging, and update the bundled
  Go toolchain to the 1.26.9 security patch.
- Retire the `sylliptor` command and legacy branding aliases. Use `alysis` or
  `alysis-code`, canonical `ALYSIS_` environment variables, `.alysis` project
  data, and `alysis-plugin.toml` manifests. Back up and migrate legacy locations
  explicitly before upgrading; this release does not move them automatically.


## 0.14.9 — Claude Haiku 5.5 on Alysis Free — 2026-10-07

- Add Claude Haiku 5.5 to the Alysis Free model picker and direct Anthropic
  profiles, with native Messages routing, a 1M context window, prompt caching,
  and adaptive thinking. Choose low, medium, high, xhigh, max, or off; Auto uses
  the model's medium default. Pricing increases 5x above 100K total prompt tokens.
- Replace the retired Sonnet Free campaign entry with Haiku 5.5. Existing
  account credits and saved model preferences are retained.

## 0.14.8 — production VSIX verification

- Run final candidate evidence validation inside the frozen Python environment,
  where its cryptographic verification dependencies are installed.
- Update the VS Code test utility to 3.1.0 so current macOS releases resolve
  their executable from the application metadata, while older versions remain supported.
- Exercise both minimum and current Stable VS Code in extension CI before tagging.
- Retry interrupted or incomplete pinned Python downloads up to three times,
  requiring the original size and SHA-256 checks to pass before extraction.

Version 0.14.7 passed main CI and PyPI publication. Its six native runtimes and
signed manifest passed, but later VSIX verification exposed these harness issues.
Existing release tags and published distributions remain unchanged. Marketplace
promotion still requires the documented acceptance and signoff gates.

## 0.14.7 — VSIX dependency audit and sidebar rendering

- Update the VS Code extension's locked source-map-js dependency to 1.2.2,
  resolving GHSA-68fv-2mgg-jv7q and restoring the release audit gate.
- Avoid repainting unchanged permission controls and settings filters during
  conversation updates, reducing sidebar render cost on Intel macOS.
- Run extension CI on Intel macOS as well as Apple Silicon before tagging releases.
- Synchronize the queued-command overflow test with actual input receipt so
  loaded CI runners exercise the intended full-inbox behavior reliably.

This replacement preserves the published 0.14.6 source tag and distributions.
The VS Code 0.3.0 beta still requires candidate installation, acceptance, and
promotion gates before Marketplace publication.

## 0.14.6 — final VSIX attestation and startup validation

- Give each final VSIX dependency report an RFC 4122 document ID accepted by
  GitHub's attestation parser. Derive it from the exact package bytes so promotion
  can reproduce the signed report without changing its identity.
- Wait for startup runtime validation before reporting installed runtime evidence,
  so a fresh installation does not report the bundled CLI as temporarily unavailable.

All six 0.14.5 native runtimes and their assembled manifest passed signing, but
final VSIX attestation failed before installation testing. This replacement
preserves the existing tags; Marketplace pre-release 0.3.0 still requires the
documented installation, acceptance, and promotion gates.

## 0.14.5 — native managed-runtime packaging

- Pin the six bundled runtimes to checksum-verified CPython 3.12.15 distributions,
  including their observed OpenSSL and Expat versions in each dependency SBOM.
- Build Linux executables with shared-library-capable Python on the existing
  glibc 2.28 baseline, and build tested, static OpenSSL 3.5.9 for Windows ARM64
  and Intel macOS cryptography.
- Sign embedded macOS libraries during packaging and verify notarization using
  Apple's documented check for standalone code. Preserve Windows API paths in Git Bash.
- Add an unsigned native build and executable smoke check for all six targets.

This source version prepares a replacement candidate after the protected `v0.14.4`
native build failed. Marketplace pre-release 0.3.0 remains subject to the documented
signing, installation, acceptance, and promotion gates.

## 0.14.4 — IDE integrations and release tooling

- Add the VS Code 0.3.0 integration with a shared sidebar, provider management, bounded editor
  context, reviewed changes, recovery checkpoints, and native host actions.
- Add shared UI transport and a JetBrains development preview using the same Python IDE bridge.
- Isolate provider credentials, handle physical workspace paths, and keep unit tests portable.
- Add six-target managed-runtime packaging, Azure OIDC Windows signing verification, Apple
  notarization/provenance contracts, and protected evidence and Marketplace promotion workflows.
- Update pinned sandbox build inputs; fresh image scans remain required.

This is a CLI/source release. Production signed VSIX packages and Marketplace publication remain
pending the [documented signing and acceptance gates](vscode-marketplace-launch.md).

Notable user-facing changes to Alysis Code are recorded here. This project follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html) while the public API remains pre-1.0.

## [Unreleased]

## [0.14.3] - 2026-09-29

### Added

- Add Claude Sonnet 5.5 to the Alysis account model picker, using native Messages
  transport, streaming, signed reasoning and tool continuation, and the shared
  hosted credit allowance.

### Changed

- Default hosted accounts to automatic prompt caching. Migrate legacy Manual
  settings only when their other cache settings match the old defaults; preserve
  Off, customized settings, and subsequent explicit choices.
- Use five-minute cache controls for hosted Sonnet and provider-managed caching
  for hosted DeepSeek, GLM, and Luna. See the
  [caching guide](hosted-prompt-caching.md) for migration details and controls.

### Fixed

- Resolve cache previews and diagnostics using each model's actual protocol,
  preserve hosted credit-limit error details, and report Sonnet reasoning usage
  without counting it twice.
- Honor the configured HTTP MCP startup timeout for initialization acknowledgements.
  Report MCP startup errors once and exit cleanly without retrying through classic chat.

## [0.14.2] - 2026-09-28

### Fixed

- Show only supported reasoning efforts for hosted Luna and clear incompatible
  settings inherited from another model. Map saved or environment-provided
  `minimal` and `ultra` settings to `low` and `max`, preventing invalid-effort
  errors during the free-credit campaign.
- Preserve the hosted gateway's capacity retry guidance and account request-limit
  messages so users can distinguish temporary capacity from exhausted credits.
- Cancel working-tip link clicks when a fast mouse drag arrives before the next
  screen repaint.

## [0.14.1] - 2026-09-25

### Added

- Add GPT-6 Luna to the Alysis Code account model picker, with hosted Responses
  routing, configurable reasoning, and stateless function-tool continuation.
  Luna uses the account's shared credit allowance alongside the Flash models.

### Fixed

- Rebuild the correct chat and compactor transports when switching between hosted
  Luna and Flash models during a conversation, while preserving the session on a
  failed switch.
- Keep hosted web search as a function tool and show the gateway's capacity,
  request, and credit-limit reasons instead of a generic rate-limit message.

## [0.14.0] - 2026-09-24

### Added

- Add GPT-6 Sol and GPT-6 Luna to the OpenAI API and ChatGPT subscription model
  choices, with pricing, context limits, and reasoning settings. Subscription
  availability follows the live account catalog.
- Add Claude Opus 5.5 to Anthropic and OpenRouter, Grok 4.7 to xAI and OpenRouter,
  Mistral's hosted GLM 5.3, and current OpenRouter model routes.
- Show DeepSeek V4.1 Flash and GLM 5.3 Flash as hosted account model choices.
- Add `/objective` commands to inspect, replace, and amend the current task across
  retries and resumed sessions.
- Allow a configurable set of public package registries for `web_fetch` while
  retaining URL and network safety checks.

### Changed

- Show clearer model names in setup and move the request timeout control to
  Advanced settings.
- Improve subagent scheduling, task evidence, and verification reporting.

### Fixed

- Suppress unexecuted tool-call markup in replies, retry once with structured
  tool calls, and report a failure if the model repeats the malformed output.
- Require AnyIO 4.14.2 or newer in the HTTP runtime dependency set.
- Keep hosted account credentials on the selected gateway when an unsupported
  model is chosen, and preserve retired Xiaomi selections without silently
  redirecting them to a different provider's model.
- Omit unsupported temperature settings for GPT-6 reasoning requests and reject
  attempts to disable reasoning for always-thinking OpenRouter models.
- Improve session recovery and deadline handling for long running work.
- Verify durable service listener ownership on macOS without requiring root access.

## [0.13.8] - 2026-09-16

### Changed

- Remove legacy chat Plan Mode, its draft/approve flow, and its prompts and toolbar
  state. Use the Architect persona for planning in chat; Forge retains its plan views
  and editor.
- Replace `/mode` with `/permissions`. Permission selections and Shift+Tab apply to
  the next user message, with the pending choice visible beside the active permissions.
- Apply persona changes and approved persona-switch proposals only after the active
  turn finishes. Preserve pending permission selections when resuming a conversation.
- Show pending steering messages and queued follow-ups. Shift+Left recalls the newest
  queued message for editing. Interruptions preserve undelivered work and wait for the
  current worker to finish before another turn starts.
- Read large Git diffs in complete pages with a content identifier that detects
  changes between pages. The agent can select a path or inspect staged changes.
- Allow a background-process wait of up to 900 seconds, bounded by the remaining
  run budget and returning early when its requested condition is met.
- Explain how to correct rejected verification commands, including how to use the
  session's configured verification contract.

### Fixed

- Keep plain assistant replies in conversation history so follow-up requests retain
  the previous answer even when the provider returns no extra metadata.
- Redact credential fields inside nested JSON, tool arguments, feedback text, and
  support bundles. Omit data that exceeds the safe redaction depth and non-UTF-8
  diagnostic artifacts that cannot be sanitized reliably.
- Clean up incomplete support bundles after cancellation or I/O errors, support long
  Windows export paths, and open report drafts without disrupting terminal output.
- Inspect Git changes without running configured diff programs, text converters,
  filesystem monitors, or content filters. Worktree reads that require content
  filters or submodule helpers return guidance for an approved shell command;
  staged diffs and unaffected scoped paths remain available.
- Preserve hosted-account explanations for rolling usage limits, concurrent requests,
  reserved credits, and temporary routing or capacity problems.

## [0.13.7] - 2026-09-11

### Added

- Rotating usage tips above the chat input while the agent works, with clickable links.
  Tips hide during dialogs and stay out of conversation history.

### Changed

- The context footer shows remaining conversation space after startup prompts and tools.
  Provider measurements and calibrated estimates inform the gauge, while capacity warnings
  continue to use the full request budget.
- Ctrl+J is the multiline input shortcut; Enter submits. The Alt+Enter alias is removed.
- Updated public documentation and contributor guidance.

### Fixed

- Setup continuation hints stay visible above the footer on small terminals and long screens.
- Benchmark wheel builds preserve local build metadata and existing build artifacts, including
  when a build fails or is interrupted.

## [0.13.6.2] - 2026-09-08

### Fixed

- **Alysis Code account setup and configuration use subscription controls.**
  Setup identifies the Alysis Code endpoint without the retired MiMo label.
  Hosted profiles show Alysis Code subscription access and account sign-in,
  reconnect, and disconnect controls instead of an API-key editor.
- **Hosted model changes no longer ask for a base URL.** The managed endpoint
  stays in place through model selection and back navigation. Custom and BYOK
  providers keep their endpoint settings.
- **Switching to an Alysis Code account keeps the correct connection.** Signing
  in refreshes the full active profile before configuration is saved, preventing
  the previous provider's URL from overwriting the hosted endpoint. Login also
  switches back to the native agent from a selected delegated runtime. Account
  status reflects the Alysis login, including after logout when an unrelated
  provider key is still saved.

## [0.13.6.1] - 2026-09-08

### Fixed

- **V4.1 Flash beta on Alysis Code Pro.** The Pro model picker now includes
  `deepseek-v4.1-flash-expires-on-0910` and `deepseek-v4-flash-vision-exp`
  with descriptions. Newly discovered models are captioned "available on your
  Alysis Code Pro plan" instead of the retired MiMo "trial" wording.

## [0.13.6] - 2026-09-08

### Added

- **DeepSeek V4.1 Flash internal beta.** `deepseek-v4.1-flash-expires-on-0910`
  (announced 2026-09-08) is now on the DeepSeek preset menu. It is a
  new-architecture model with native multimodal input, served on the unchanged
  `https://api.deepseek.com` base URL under a temporary id that stops resolving
  on 2026-09-10; DeepSeek bills it at the `deepseek-v4-flash` rate and caps
  accounts at 20 concurrent requests. Registry metadata assumes the V4 Flash
  shape (1M context, 384K output, vision, thinking `low|high|max`) until
  DeepSeek publishes the GA id and limits. `deepseek-v4-pro` stays the default.

### Changed

- **DeepSeek footer labels follow vendor spelling.** Names now appear as
  `DeepSeek-V4-Pro` and `DeepSeek-V4.1-Flash`; dated beta ids omit their
  `-expires-on-<date>` suffix from the displayed label.

## [0.13.5] - 2026-09-07

### Added

- Ship eight bundled workflow skills: `address-pr-comments`, `code-review`,
  `commit`, `debug`, `fix-ci`, `release-notes`, `security-review`, and `skill-creator`.
- Select a relevant skill automatically with a bounded, reasoning-off model call;
  read its instructions before other task tools, with ordinary routing as fallback.
- Invoke skills with `$<name> [task]` at an idle chat prompt, with live completion
  and one-turn attachment. `/skill` remains supported.
- Add `bundled_skills_enabled` configuration, project and user override precedence,
  and model-in-loop bundled workflow evaluations with launch-readiness checks.

### Fixed

- Harden skill instruction boundaries, selection ordering, and per-turn cleanup.
- Preserve resolved skill settings in child agents and restore slash completion.
- Recognize silent and inline verification results and preserve authoritative
  verification evidence when supplemental checks run.
- Bound stalled OpenAI-compatible and Responses streams, including traffic that
  contains no meaningful progress.

## [0.13.4] - 2026-09-05

Model-catalog and TUI-access refresh.

### Added

- Added GPT-6 Astra as the default OpenAI model, with aliases, pricing, context-window,
  reasoning, OpenRouter, and ChatGPT-subscription metadata.
- Added newly available first-party and gateway routes for Claude Fable 5.1, Gemini 3.8
  Flash, Qwen 3.8, GLM-5.3, Kimi K3, Doubao Seed 2.1, DeepSeek V4 snapshots, Grok 4.6,
  and related hosted variants.

### Changed

- Refreshed every hosted preset's model picker, aliases, validation model, retirement
  mappings, pricing, context limits, and reasoning contracts against provider catalogs.
- Updated TUI model labels to preserve vendor naming and made profile pickers show each
  profile's model, host, active state, retired-model state, and duplicates.
- Migrated the Perplexity preset from the retiring Sonar Chat Completions endpoint to the
  Agent API, including hosted web search and saved-profile migration.
- Replaced the OpenAI economy and validation model with GPT-5.6 Luna and kept
  GPT-5.3 Codex limited to the Responses preset.

### Fixed

- OpenAI Chat Completions now uses `max_completion_tokens` for GPT-5 and newer models.
- Native Gemini tool and response schemas are projected onto Gemini's supported OpenAPI
  subset before requests are sent.

## [0.13.3] - 2026-08-28

### Fixed

- Restored the Ubuntu Python 3.11 and 3.12 CI jobs after the repository cleanup by aligning Ruff
  formatting, updating moved sandbox contract paths, preserving the security-documentation
  contract, making immediate shell-output coverage independent of thread scheduling, and allowing
  harmless floating-point clock precision in deadline coverage.

## [0.13.2] - 2026-08-28

Public launch and repository-layout refresh.

### Added

- A theme-adaptive README banner with dedicated light and dark artwork.
- `alysis-code` as the canonical executable, while retaining `alysis` as the short alias.

### Changed

- Simplified the public README around installation, core capabilities, modes, and documentation.
- Moved governance files under `.github/`, release and changelog documents under `docs/`, and
  sandbox and benchmark sources under `scripts/` for a cleaner repository root.
- Legacy Sylliptor environment and command compatibility now forwards silently while retaining
  diagnostic logging for support.

### Fixed

- Device-login approval URLs now remain pinned to the configured Alysis site instead of trusting
  a backend-provided origin.

## [0.13.1] - 2026-08-27

### Fixed

- Kept terminal input, selection, scrolling, paste hints, and theme behavior consistent across
  chat and configuration screens.
- Made intentional clean stops exit successfully while preserving non-zero exits for genuine
  failures and unknown stop reasons.
- Added bounded retries for connections interrupted during a response, with consistent deadline
  and diagnostic reporting.

## [0.13.0] - 2026-08-26

### Changed

- Renamed Sylliptor to Alysis Code. The package is now `alysis-code`, the command is `alysis`, and
  the Python module is `alysis_code`.
- Preserved the deprecated `sylliptor` command and migration support for existing configuration,
  credentials, plugins, and project directories. See the [migration guide](migration-alysis-code.md).
- Improved run-budget handling, deadline-aware shell waits, persistent services, edit diagnostics,
  sampling controls, and build provenance.

### Security

- Added redaction at log and telemetry write boundaries for credential-shaped values.

## [0.12.0] - 2026-08-18

### Added

- Added Code, Architect, Ask, and Debug personas.
- Added provider-neutral Terminal-Bench and Harbor adapters.
- Added deterministic release builds, dependency auditing, SBOM generation, and provenance
  attestations.

### Changed

- Improved evidence-based finalization, blocker reporting, provider authentication, model
  discovery, context management, and verification repair.
- Strengthened boundaries around credentials, protected paths, filesystem access, and sensitive
  tool output.

## [0.11.2] - 2026-07-27

### Added

- Added route arbitration, turn-contract enforcement, regression baselines, and evidence-backed
  completion checks.
- Added tracked process cleanup, workspace provisioning, incomplete-subagent containment, and new
  Moonshot/Kimi model presets.
- Added a master switch for web tools and search backends.

### Changed

- Refreshed the ChatGPT subscription model catalog and provider-reported final-answer handling.

## [0.11.1] - 2026-07-20

### Changed

- Redesigned the interactive configuration screen with grouped settings, clearer summaries, and
  improved provider and model selection.
- Added provider-specific reasoning controls and clearer per-role model overrides.

### Fixed

- Applied configuration changes made before the first message without restarting the terminal UI.
- Corrected input-budget calculations for shared-window models.

## [0.11.0] - 2026-07-18

### Added

- Added specialist subagent roles and capability-aware delegation.
- Added live subagent progress and result attribution to the terminal UI.
- Added an opt-in visual designer for image generation.

### Security

- Constrained child tools, execution modes, deadlines, and result handling so delegated output
  cannot change parent authority or permissions.

## [0.10.0] - 2026-07-13

### Added

- Added ChatGPT Codex subscription login, encrypted refreshable credentials, and live model
  discovery.
- Added DDGS web search as a keyless fallback and expanded hosted search support.
- Added repository mapping, focused test discovery, cached update prompts, and safer workspace
  previews.

### Changed

- Improved provider-aware prompt caching, usage accounting, terminal navigation, Forge planning,
  and OpenAI Responses streaming recovery.

## [0.9.8] - 2026-06-29

### Added

- Added stronger completion contracts and verification evidence for one-shot and managed tasks.
- Added shell waiting, durable service tools, and stricter web-fetch provenance.

### Changed

- Improved Forge verification, runtime deadlines, provider adapters, usage tracking, and recovery
  from unknown tool calls.

## Earlier releases

Release notes for versions before 0.9.8 remain available in the
[GitHub Releases archive](https://github.com/AlysisAi/AlysisCode/releases).

[Unreleased]: https://github.com/AlysisAi/AlysisCode/compare/v0.14.1...HEAD
[0.14.1]: https://github.com/AlysisAi/AlysisCode/compare/v0.14.0...v0.14.1
[0.14.0]: https://github.com/AlysisAi/AlysisCode/compare/v0.13.8...v0.14.0
[0.13.8]: https://github.com/AlysisAi/AlysisCode/compare/v0.13.7...v0.13.8
[0.13.7]: https://github.com/AlysisAi/AlysisCode/compare/v0.13.6.2...v0.13.7
[0.13.6.2]: https://github.com/AlysisAi/AlysisCode/compare/v0.13.6.1...v0.13.6.2
[0.13.6.1]: https://github.com/AlysisAi/AlysisCode/compare/v0.13.6...v0.13.6.1
[0.13.6]: https://github.com/AlysisAi/AlysisCode/compare/v0.13.5...v0.13.6
[0.13.5]: https://github.com/AlysisAi/AlysisCode/compare/v0.13.4...v0.13.5
[0.13.4]: https://github.com/AlysisAi/AlysisCode/compare/v0.13.3...v0.13.4
[0.13.3]: https://github.com/AlysisAi/AlysisCode/compare/v0.13.2...v0.13.3
[0.13.2]: https://github.com/AlysisAi/AlysisCode/compare/v0.13.1...v0.13.2
[0.13.1]: https://github.com/AlysisAi/AlysisCode/compare/v0.13.0...v0.13.1
[0.13.0]: https://github.com/AlysisAi/AlysisCode/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/AlysisAi/AlysisCode/compare/v0.11.2...v0.12.0
[0.11.2]: https://github.com/AlysisAi/AlysisCode/compare/v0.11.1...v0.11.2
[0.11.1]: https://github.com/AlysisAi/AlysisCode/compare/v0.11.0...v0.11.1
[0.11.0]: https://github.com/AlysisAi/AlysisCode/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/AlysisAi/AlysisCode/compare/v0.9.8...v0.10.0
[0.9.8]: https://github.com/AlysisAi/AlysisCode/releases/tag/v0.9.8
