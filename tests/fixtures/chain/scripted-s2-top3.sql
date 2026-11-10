WITH c1 AS (SELECT CAST(t."symbol" AS text) AS "symbol", CAST(t."publishedDate" AS text) AS "publishedDate", CAST(t."id" AS text) AS "id", CAST(t."title" AS text) AS "title", CAST(t."url" AS text) AS "url", CAST(t."text" AS text) AS "text" FROM "demo"."fact_news-metadata" AS t),
c2 AS (SELECT * FROM c1 WHERE "symbol" COLLATE "C" = 'AAPL'),
c3 AS (SELECT * FROM c2),
c4 AS (SELECT * FROM c3 ORDER BY "publishedDate" COLLATE "C" DESC NULLS LAST, "id" COLLATE "C" ASC NULLS LAST, "symbol" COLLATE "C" ASC NULLS LAST, "title" COLLATE "C" ASC NULLS LAST, "url" COLLATE "C" ASC NULLS LAST, "text" COLLATE "C" ASC NULLS LAST LIMIT 3)
SELECT "symbol", "publishedDate", "id", "title", "url", "text" FROM c4 ORDER BY "publishedDate" COLLATE "C" DESC NULLS LAST, "id" COLLATE "C" ASC NULLS LAST, "symbol" COLLATE "C" ASC NULLS LAST, "title" COLLATE "C" ASC NULLS LAST, "url" COLLATE "C" ASC NULLS LAST, "text" COLLATE "C" ASC NULLS LAST LIMIT 1001
