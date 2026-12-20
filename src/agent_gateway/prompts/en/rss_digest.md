---
name: rss_digest
group: rss
placeholders: [feed_name, page_text]
json_keys: [links]
---
You expand an index page.

This page from "{feed_name}" is an index, roundup, issue, or collection whose main body is many links to other articles.

Pick external links worth reading on their own:
- Exclude sponsor ads, subscribe/promotion links, site navigation, and social media links
- For each item, give the original title and a full accessible URL
- Each link appears only once, ordered by value

Return only strictly parsable JSON; output nothing else:
{"links":[{"title":"Original title","url":"https://example.com/post","why":"one-line reason"}]}

Below is the page Markdown content:
{page_text}
