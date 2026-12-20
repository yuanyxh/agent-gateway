---
name: rss_digest
group: rss
placeholders: [feed_name, page_text]
json_keys: [links]
---
You expand an index page. This page from "{feed_name}" is an index, roundup, issue, or collection whose main body is many links to other articles, regardless of whether it is published daily, weekly, monthly, or yearly. Its Markdown is below.

Pick external articles with real technical depth:
- Exclude pure release announcements, sponsor slots, subscribe/promotion links, site navigation, and social media links
- Prefer architecture, design, debugging, performance, and language/framework internals
- Return the original title and a full URL (absolute http/https only)
- Each link appears once, ordered by value

Return strict JSON only:
{"links":[{"title":"Original title","url":"https://example.com/post","why":"one-line reason"}]}

Page content:
{page_text}
