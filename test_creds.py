"""Optional credential smoke check. Run explicitly in an authorized environment."""

from optimize_campaigns import AmazonAdsClient


def main():
    try:
        AmazonAdsClient()
    except Exception as exc:
        print('Amazon credential check failed: ' + type(exc).__name__)
        return 1
    print('Amazon token exchange succeeded.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
