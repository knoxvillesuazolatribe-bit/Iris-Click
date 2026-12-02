"""Websites "Open ..." and "Go to ..." know by name (https only). Saved App tiles are added in shortcuts.py."""

# spoken name(s), separated by | -> address
SITES: dict[str, str] = {
    "facebook": "https://www.facebook.com", "messenger|messenger desktop|messenger app": "https://www.messenger.com",
    "youtube": "https://www.youtube.com", "google": "https://www.google.com",
    "gmail": "https://mail.google.com",
    # Social and messages
    "instagram": "https://www.instagram.com", "tiktok|tik tok": "https://www.tiktok.com",
    "twitter": "https://x.com", "reddit": "https://www.reddit.com", "linkedin|linked in": "https://www.linkedin.com",
    "pinterest": "https://www.pinterest.com", "threads": "https://www.threads.net",
    "whatsapp|whatsapp web": "https://web.whatsapp.com", "telegram|telegram web": "https://web.telegram.org",
    "viber": "https://www.viber.com", "discord": "https://discord.com/app", "quora": "https://www.quora.com",
    # Mail, meetings and work
    "outlook|outlook mail|hotmail": "https://outlook.live.com", "yahoo|yahoo mail": "https://mail.yahoo.com",
    "zoom": "https://zoom.us", "microsoft teams|teams": "https://teams.microsoft.com",
    "google meet": "https://meet.google.com", "google chat": "https://chat.google.com",
    "google docs": "https://docs.google.com/document", "google sheets": "https://docs.google.com/spreadsheets",
    "google slides": "https://docs.google.com/presentation", "google forms": "https://docs.google.com/forms",
    "google drive": "https://drive.google.com", "google calendar": "https://calendar.google.com",
    "google classroom": "https://classroom.google.com", "google photos": "https://photos.google.com",
    "google maps|maps": "https://maps.google.com", "google translate|translate": "https://translate.google.com",
    "google scholar": "https://scholar.google.com", "google news": "https://news.google.com",
    "office|microsoft office|office online": "https://www.office.com", "onedrive|one drive": "https://onedrive.live.com",
    "dropbox": "https://www.dropbox.com", "canva": "https://www.canva.com", "notion": "https://www.notion.so",
    "trello": "https://trello.com", "slack": "https://app.slack.com", "figma": "https://www.figma.com",
    # Study, code and reference
    "chatgpt|chat g p t": "https://chatgpt.com", "claude": "https://claude.ai", "gemini": "https://gemini.google.com",
    "copilot": "https://copilot.microsoft.com", "perplexity": "https://www.perplexity.ai",
    "github|git hub": "https://github.com", "stack overflow": "https://stackoverflow.com",
    "wikipedia": "https://www.wikipedia.org", "khan academy": "https://www.khanacademy.org",
    "coursera": "https://www.coursera.org", "quizlet": "https://quizlet.com", "grammarly": "https://www.grammarly.com",
    "duolingo": "https://www.duolingo.com", "university of cebu": "https://uc.edu.ph", "w three schools": "https://www.w3schools.com",
    # Daily life and entertainment
    "netflix": "https://www.netflix.com", "spotify": "https://open.spotify.com", "twitch": "https://www.twitch.tv",
    "shopee": "https://shopee.ph", "lazada": "https://www.lazada.com.ph", "amazon": "https://www.amazon.com",
    "grab": "https://www.grab.com/ph", "rappler": "https://www.rappler.com", "inquirer": "https://www.inquirer.net",
    "g m a news|gma news": "https://www.gmanetwork.com/news", "bing": "https://www.bing.com",
    # Government services (Philippines)
    "philhealth|phil health": "https://www.philhealth.gov.ph", "s s s|sss": "https://www.sss.gov.ph",
    "pag ibig|pagibig": "https://www.pagibigfund.gov.ph", "pag asa|pagasa": "https://www.pagasa.dost.gov.ph",
}


def spoken_sites() -> list[tuple[str, str, str]]:
    """(spoken name, shown name, address) for every built-in site."""
    rows = []
    for names, url in SITES.items():
        spoken = names.split("|")
        rows += [(name, LABELS.get(spoken[0], spoken[0].title()), url) for name in spoken]
    return rows


LABELS = {"youtube": "YouTube", "tiktok": "TikTok", "linkedin": "LinkedIn", "whatsapp": "WhatsApp",
          "chatgpt": "ChatGPT", "github": "GitHub", "onedrive": "OneDrive", "philhealth": "PhilHealth",
          "s s s": "SSS", "g m a news": "GMA News", "pag ibig": "Pag-IBIG", "pag asa": "PAGASA",
          "w three schools": "W3Schools", "twitter": "X (Twitter)"}
