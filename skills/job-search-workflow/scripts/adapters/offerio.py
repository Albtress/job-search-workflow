"""Offerio public jobs, using the same crawl as the standalone CLI."""
import offerio_scraper

SOURCE = 'offerio'


def crawl(fetch, options, run_dir, summary, roles):
    defaults = {'query': '', 'city': '', 'job_type': '校招', 'degree': '',
                'max_pages': 2, 'page_size': offerio_scraper.DEFAULT_PAGE_SIZE}
    if options.keys() - defaults.keys():
        raise ValueError('offerio 包含未知配置字段')
    settings = dict(defaults, **options)
    for key in ('max_pages', 'page_size'):
        if type(settings[key]) is not int or settings[key] < 1:
            raise ValueError(key + ' 须为正整数')
    fields = {'query': 'search', 'city': 'city', 'job_type': 'jobType', 'degree': 'degree'}
    if any(not isinstance(settings[key], str) for key in fields):
        raise ValueError('offerio 查询过滤条件须为字符串')
    if settings['job_type'] not in ('', '校招', '实习'):
        raise ValueError('offerio.job_type 须为校招、实习或空字符串')
    params = {api_key: settings[key] for key, api_key in fields.items() if settings[key]}
    summary.update(params=params, max_pages=settings['max_pages'])
    return offerio_scraper.crawl_gated(
        fetch, params, settings['max_pages'], settings['page_size'], run_dir, summary)
