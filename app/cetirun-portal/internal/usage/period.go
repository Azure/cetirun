// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package usage

import (
	"errors"
	"fmt"
	"time"
)

// MaxDays bounds the period of a usage request. The daily usage view keeps
// its rows for 400 days by default.
const MaxDays = 400

const dayLayout = "2006-01-02"

// Period is a range of whole days in UTC.
type Period struct {
	// From is the start of the first day.
	From time.Time
	// To is the start of the day after the last day.
	To time.Time
}

// FromDay is the first day of the period, as YYYY-MM-DD.
func (p Period) FromDay() string { return p.From.Format(dayLayout) }

// ToDay is the last day of the period, as YYYY-MM-DD.
func (p Period) ToDay() string { return p.To.AddDate(0, 0, -1).Format(dayLayout) }

// Days is the number of days of the period.
func (p Period) Days() int { return int(p.To.Sub(p.From) / (24 * time.Hour)) }

// RequestError is a request that the usage report refuses.
type RequestError struct{ Message string }

func (e *RequestError) Error() string { return e.Message }

func startOfDay(t time.Time) time.Time {
	t = t.UTC()
	return time.Date(t.Year(), t.Month(), t.Day(), 0, 0, 0, 0, time.UTC)
}

// ParsePeriod reads a period of days in UTC, from fromDay to toDay, both
// included, as YYYY-MM-DD. Without toDay, it ends today; without fromDay, it
// starts on the first day of the month of its last day. It has at most
// MaxDays days, all of them within the last MaxDays days, today included.
func ParsePeriod(fromDay, toDay string, now time.Time) (Period, error) {
	today := startOfDay(now)
	last := today
	if toDay != "" {
		day, err := time.Parse(dayLayout, toDay)
		if err != nil {
			return Period{}, &RequestError{"toDay must be a day in UTC, as YYYY-MM-DD"}
		}
		last = day
	}
	first := time.Date(last.Year(), last.Month(), 1, 0, 0, 0, 0, time.UTC)
	if fromDay != "" {
		day, err := time.Parse(dayLayout, fromDay)
		if err != nil {
			return Period{}, &RequestError{"fromDay must be a day in UTC, as YYYY-MM-DD"}
		}
		first = day
	}
	switch {
	case last.After(today):
		return Period{}, &RequestError{"toDay must not be after today, in UTC"}
	case first.After(last):
		return Period{}, &RequestError{"fromDay must not be after toDay"}
	case first.Before(today.AddDate(0, 0, 1-MaxDays)):
		return Period{}, &RequestError{fmt.Sprintf("fromDay must be within the last %d days, today included", MaxDays)}
	}
	return Period{From: first, To: last.AddDate(0, 0, 1)}, nil
}

// LastDays is the period of the last days, today included.
func LastDays(days int, now time.Time) (Period, error) {
	if days < 1 || days > MaxDays {
		return Period{}, &RequestError{fmt.Sprintf("days must be a number from 1 to %d", MaxDays)}
	}
	today := startOfDay(now)
	return Period{From: today.AddDate(0, 0, 1-days), To: today.AddDate(0, 0, 1)}, nil
}

// IsRequestError reports whether the usage report refused the request.
func IsRequestError(err error) bool {
	var requestError *RequestError
	return errors.As(err, &requestError)
}
