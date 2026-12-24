import React, { useState } from 'react';

interface StarRatingProps {
  value: number;
  itemId: string;
  onUpdate: (value: number) => void;
  readOnly?: boolean;
}

const StarIcon: React.FC<{ filled: boolean }> = ({ filled }) => (
  <svg
    viewBox="0 0 24 24"
    width="20"
    height="20"
    fill={filled ? 'currentColor' : 'none'}
    stroke="currentColor"
    strokeWidth="1.8"
    strokeLinecap="round"
    strokeLinejoin="round"
    aria-hidden="true"
  >
    <polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2" />
  </svg>
);

const StarRating: React.FC<StarRatingProps> = ({
  value = 0,
  itemId,
  onUpdate,
  readOnly = false,
}) => {
  const [rating, setRating] = useState(value || 0);
  const [hover, setHover] = useState(0);

  const handleClick = async (star: number) => {
    if (readOnly) return;

    setRating(star);
    onUpdate(star);

    try {
      const response = await fetch(`/api/v1/plugins/rating/items/${encodeURIComponent(itemId)}/rating`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ rating: star }),
      });

      if (!response.ok) {
        console.error('Failed to update rating');
      }
    } catch (error) {
      console.error('Error updating rating:', error);
    }
  };

  const containerStyle: React.CSSProperties = {
    display: 'inline-flex',
    alignItems: 'center',
    gap: '2px',
  };

  const buttonStyle = (filled: boolean): React.CSSProperties => ({
    display: 'inline-flex',
    alignItems: 'center',
    justifyContent: 'center',
    padding: 0,
    border: 'none',
    background: 'transparent',
    cursor: readOnly ? 'default' : 'pointer',
    color: filled ? '#d97706' : '#cbd5e1',
    transition: 'color 0.15s ease',
  });

  const activeLevel = hover || rating;

  return (
    <div style={containerStyle} role="group" aria-label="Star rating">
      {[1, 2, 3, 4, 5].map((star) => {
        const filled = star <= activeLevel;
        return (
          <button
            key={star}
            type="button"
            disabled={readOnly}
            aria-label={`Rate ${star} out of 5`}
            aria-pressed={star <= rating}
            style={buttonStyle(filled)}
            onClick={() => handleClick(star)}
            onMouseEnter={() => !readOnly && setHover(star)}
            onMouseLeave={() => !readOnly && setHover(0)}
          >
            <StarIcon filled={filled} />
          </button>
        );
      })}
    </div>
  );
};

export default StarRating;
